import asyncio
import logging
from collections.abc import Awaitable, Callable, Coroutine
from typing import Any, cast

import pytest
from mcp.types import (
    CallToolResult,
    GetPromptResult,
    ListPromptsResult,
    ListResourcesResult,
    ReadResourceResult,
    Tool as MCPTool,
)

from agents import _debug
from agents.mcp import MCPServer, MCPServerManager, manager as manager_module
from agents.mcp._logging import get_mcp_server_log_name
from agents.run_context import RunContextWrapper

from .model_compat import ListResourceTemplatesResult

TEST_TIMEOUT_SECONDS = 1


class TaskBoundServer(MCPServer):
    def __init__(self) -> None:
        super().__init__()
        self._connect_task: asyncio.Task[object] | None = None
        self.cleaned = False

    @property
    def name(self) -> str:
        return "task-bound"

    async def connect(self) -> None:
        self._connect_task = asyncio.current_task()

    async def cleanup(self) -> None:
        if self._connect_task is None:
            raise RuntimeError("Server was not connected")
        if asyncio.current_task() is not self._connect_task:
            raise RuntimeError("Attempted to exit cancel scope in a different task")
        self.cleaned = True

    async def list_tools(
        self, run_context: RunContextWrapper[Any] | None = None, agent: Any | None = None
    ) -> list[MCPTool]:
        raise NotImplementedError

    async def call_tool(
        self,
        tool_name: str,
        arguments: dict[str, Any] | None,
        meta: dict[str, Any] | None = None,
    ) -> CallToolResult:
        raise NotImplementedError

    async def list_prompts(self) -> ListPromptsResult:
        raise NotImplementedError

    async def get_prompt(
        self, name: str, arguments: dict[str, Any] | None = None
    ) -> GetPromptResult:
        raise NotImplementedError

    async def list_resources(self, cursor: str | None = None) -> ListResourcesResult:
        return ListResourcesResult(resources=[])

    async def list_resource_templates(
        self, cursor: str | None = None
    ) -> ListResourceTemplatesResult:
        return ListResourceTemplatesResult(resourceTemplates=[])

    async def read_resource(self, uri: str) -> ReadResourceResult:
        return ReadResourceResult(contents=[])


class BlockingCleanupServer(TaskBoundServer):
    def __init__(self) -> None:
        super().__init__()
        self.cleanup_started = asyncio.Event()
        self.allow_cleanup = asyncio.Event()
        self.cleanup_finished = asyncio.Event()
        self.connect_calls = 0
        self.cleanup_calls = 0
        self.active_generation: int | None = None

    async def connect(self) -> None:
        await super().connect()
        self.connect_calls += 1
        self.active_generation = self.connect_calls
        self.cleaned = False

    async def cleanup(self) -> None:
        self.cleanup_calls += 1
        self.cleanup_started.set()
        await self.allow_cleanup.wait()
        self.active_generation = None
        try:
            await super().cleanup()
        finally:
            self.cleanup_finished.set()


class BlockingCleanupFailureServer(TaskBoundServer):
    def __init__(self) -> None:
        super().__init__()
        self.cleanup_started = asyncio.Event()
        self.allow_cleanup = asyncio.Event()
        self.connect_calls = 0
        self.cleanup_calls = 0

    async def connect(self) -> None:
        await super().connect()
        self.connect_calls += 1
        if self.connect_calls == 1:
            raise RuntimeError("connect failed")

    async def cleanup(self) -> None:
        self.cleanup_calls += 1
        self.cleanup_started.set()
        await self.allow_cleanup.wait()
        raise RuntimeError("cleanup failed")


class FlakyServer(MCPServer):
    def __init__(self, failures: int) -> None:
        super().__init__()
        self.failures_remaining = failures
        self.connect_calls = 0

    @property
    def name(self) -> str:
        return "flaky"

    async def connect(self) -> None:
        self.connect_calls += 1
        if self.failures_remaining > 0:
            self.failures_remaining -= 1
            raise RuntimeError("connect failed")

    async def cleanup(self) -> None:
        return None

    async def list_tools(
        self, run_context: RunContextWrapper[Any] | None = None, agent: Any | None = None
    ) -> list[MCPTool]:
        raise NotImplementedError

    async def call_tool(
        self,
        tool_name: str,
        arguments: dict[str, Any] | None,
        meta: dict[str, Any] | None = None,
    ) -> CallToolResult:
        raise NotImplementedError

    async def list_prompts(self) -> ListPromptsResult:
        raise NotImplementedError

    async def get_prompt(
        self, name: str, arguments: dict[str, Any] | None = None
    ) -> GetPromptResult:
        raise NotImplementedError

    async def list_resources(self, cursor: str | None = None) -> ListResourcesResult:
        return ListResourcesResult(resources=[])

    async def list_resource_templates(
        self, cursor: str | None = None
    ) -> ListResourceTemplatesResult:
        return ListResourceTemplatesResult(resourceTemplates=[])

    async def read_resource(self, uri: str) -> ReadResourceResult:
        return ReadResourceResult(contents=[])


class StackServer(FlakyServer):
    def __init__(
        self, live: list[MCPServer], *, failures: int = 0, keep_open_on_failure: bool = False
    ) -> None:
        super().__init__(failures=failures)
        self._live = live
        self._keep_open_on_failure = keep_open_on_failure

    async def connect(self) -> None:
        if self in self._live:
            raise RuntimeError("Connection is already open")
        if self._keep_open_on_failure and self.failures_remaining:
            self._live.append(self)
        await super().connect()
        self._live.append(self)

    async def cleanup(self) -> None:
        if self not in self._live:
            return
        # MCP 1.x transports require nested contexts to close in reverse acquisition order.
        if self._live[-1] is not self:
            raise RuntimeError("Connection is not at the top of the stack")
        self._live.pop()


class PartialFailureServer(FlakyServer):
    def __init__(self, *, fail_cleanup: bool = False) -> None:
        super().__init__(failures=0)
        self.fail_cleanup = fail_cleanup
        self.cleanup_calls = 0
        self.resource_open = False
        self._connect_task: asyncio.Task[object] | None = None

    @property
    def name(self) -> str:
        return "partial-failure"

    async def connect(self) -> None:
        self.connect_calls += 1
        self._connect_task = asyncio.current_task()
        if self.resource_open:
            raise RuntimeError("connect called without cleanup")
        self.resource_open = True
        if self.connect_calls == 1:
            raise RuntimeError("connect failed after opening resource")

    async def cleanup(self) -> None:
        self.cleanup_calls += 1
        if asyncio.current_task() is not self._connect_task:
            raise RuntimeError("Attempted to exit cancel scope in a different task")
        if self.fail_cleanup:
            raise RuntimeError("cleanup failed")
        self.resource_open = False


class HandleCountingServer(FlakyServer):
    """Model a transport that can reopen over a live handle without reporting an error."""

    def __init__(self) -> None:
        super().__init__(failures=0)
        self.live_handles = 0
        self.cleanup_error: BaseException | None = None

    async def connect(self) -> None:
        await super().connect()
        self.live_handles += 1

    async def cleanup(self) -> None:
        if self.cleanup_error is not None:
            raise self.cleanup_error
        if self.live_handles:
            self.live_handles -= 1


class SensitiveNamedServer(FlakyServer):
    def __init__(self, name: str) -> None:
        super().__init__(failures=1)
        self._name = name
        self.name_reads = 0

    @property
    def name(self) -> str:
        self.name_reads += 1
        return self._name

    async def connect(self) -> None:
        raise RuntimeError("SECRET_MCP_CONNECT_ERROR")


class CleanupAwareServer(MCPServer):
    def __init__(self) -> None:
        super().__init__()
        self.connect_calls = 0
        self.cleanup_calls = 0

    @property
    def name(self) -> str:
        return "cleanup-aware"

    async def connect(self) -> None:
        if self.connect_calls > self.cleanup_calls:
            raise RuntimeError("connect called without cleanup")
        self.connect_calls += 1

    async def cleanup(self) -> None:
        self.cleanup_calls += 1

    async def list_tools(
        self, run_context: RunContextWrapper[Any] | None = None, agent: Any | None = None
    ) -> list[MCPTool]:
        raise NotImplementedError

    async def call_tool(
        self,
        tool_name: str,
        arguments: dict[str, Any] | None,
        meta: dict[str, Any] | None = None,
    ) -> CallToolResult:
        raise NotImplementedError

    async def list_prompts(self) -> ListPromptsResult:
        raise NotImplementedError

    async def get_prompt(
        self, name: str, arguments: dict[str, Any] | None = None
    ) -> GetPromptResult:
        raise NotImplementedError

    async def list_resources(self, cursor: str | None = None) -> ListResourcesResult:
        return ListResourcesResult(resources=[])

    async def list_resource_templates(
        self, cursor: str | None = None
    ) -> ListResourceTemplatesResult:
        return ListResourceTemplatesResult(resourceTemplates=[])

    async def read_resource(self, uri: str) -> ReadResourceResult:
        return ReadResourceResult(contents=[])


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("ordinary-server", "ordinary-server"),
        (
            "sse: https://user:password@example.test/events?token=secret#fragment",
            "sse: https://example.test/events",
        ),
        (
            "streamable_http: https://example.test/mcp?token=secret",
            "streamable_http: https://example.test/mcp",
        ),
        (
            "streamable_http: https://user:password@example.test:8443/mcp?token=secret",
            "streamable_http: https://example.test:8443/mcp",
        ),
        ("streamable_http: https://[::1]:8000/mcp", "streamable_http: https://[::1]:8000/mcp"),
        (
            "streamable-http: https://example.test/mcp#secret",
            "streamable-http: https://example.test/mcp",
        ),
        (
            "streamable_http: https://user:password@[invalid/mcp?token=secret",
            "streamable_http: <invalid-url>",
        ),
        (
            "streamable_http: https://user:password/mcp?token=secret",
            "streamable_http: <invalid-url>",
        ),
        ("https://user:password@example.test/mcp?token=secret", "https://example.test/mcp"),
        ("https://user:password@[invalid/mcp?token=secret", "<invalid-url>"),
        ("stdio: python server.py?token=secret", "stdio: python server.py?token=secret"),
    ],
)
def test_get_mcp_server_log_name(name: str, expected: str) -> None:
    assert get_mcp_server_log_name(name) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("redacted", [True, False])
@pytest.mark.parametrize(
    ("server_name", "diagnostic_sentinel", "always_hidden"),
    [
        (
            "streamable_http: https://SECRET_CREDENTIAL@example.test/"
            "SECRET_MCP_PATH?token=SECRET_MCP_QUERY#SECRET_MCP_FRAGMENT",
            "SECRET_MCP_PATH",
            ("SECRET_CREDENTIAL", "SECRET_MCP_QUERY", "SECRET_MCP_FRAGMENT"),
        ),
        (
            "SECRET_CUSTOM_MCP_SERVER_NAME",
            "SECRET_CUSTOM_MCP_SERVER_NAME",
            (),
        ),
    ],
)
async def test_manager_sanitizes_url_derived_server_names_in_failure_logs(
    monkeypatch,
    caplog,
    redacted: bool,
    server_name: str,
    diagnostic_sentinel: str,
    always_hidden: tuple[str, ...],
) -> None:
    monkeypatch.setattr(_debug, "DONT_LOG_TOOL_DATA", redacted)
    server = SensitiveNamedServer(server_name)
    manager = MCPServerManager([server])

    with caplog.at_level(logging.ERROR, logger="openai.agents"):
        await manager.connect_all()

    assert (diagnostic_sentinel not in caplog.text) is redacted
    assert server.name_reads == (0 if redacted else 1)
    for sentinel in always_hidden:
        assert sentinel not in caplog.text
    assert ("SECRET_MCP_CONNECT_ERROR" not in caplog.text) is redacted


class CancelledServer(MCPServer):
    def __init__(self) -> None:
        super().__init__()
        self.resource_open = False
        self.cleanup_calls = 0

    @property
    def name(self) -> str:
        return "cancelled"

    async def connect(self) -> None:
        # Simulate a transport that opened resources before cancellation.
        self.resource_open = True
        raise asyncio.CancelledError()

    async def cleanup(self) -> None:
        self.cleanup_calls += 1
        self.resource_open = False

    async def list_tools(
        self, run_context: RunContextWrapper[Any] | None = None, agent: Any | None = None
    ) -> list[MCPTool]:
        raise NotImplementedError

    async def call_tool(
        self,
        tool_name: str,
        arguments: dict[str, Any] | None,
        meta: dict[str, Any] | None = None,
    ) -> CallToolResult:
        raise NotImplementedError

    async def list_prompts(self) -> ListPromptsResult:
        raise NotImplementedError

    async def get_prompt(
        self, name: str, arguments: dict[str, Any] | None = None
    ) -> GetPromptResult:
        raise NotImplementedError

    async def list_resources(self, cursor: str | None = None) -> ListResourcesResult:
        return ListResourcesResult(resources=[])

    async def list_resource_templates(
        self, cursor: str | None = None
    ) -> ListResourceTemplatesResult:
        return ListResourceTemplatesResult(resourceTemplates=[])

    async def read_resource(self, uri: str) -> ReadResourceResult:
        return ReadResourceResult(contents=[])


class FailingTaskBoundServer(TaskBoundServer):
    @property
    def name(self) -> str:
        return "failing-task-bound"

    async def connect(self) -> None:
        await super().connect()
        raise RuntimeError("connect failed")


class FatalError(BaseException):
    pass


class FatalTaskBoundServer(TaskBoundServer):
    @property
    def name(self) -> str:
        return "fatal-task-bound"

    async def connect(self) -> None:
        await super().connect()
        raise FatalError("fatal connect failed")


class CleanupFailingServer(TaskBoundServer):
    @property
    def name(self) -> str:
        return "cleanup-failing"

    async def cleanup(self) -> None:
        await super().cleanup()
        raise RuntimeError("cleanup failed")


@pytest.mark.parametrize("field_name", ["connect_timeout_seconds", "cleanup_timeout_seconds"])
@pytest.mark.parametrize(
    ("timeout_seconds", "error_type"),
    [
        (True, TypeError),
        ("1", TypeError),
        (0, ValueError),
        (-1, ValueError),
        (float("nan"), ValueError),
        (float("inf"), ValueError),
        (10**400, ValueError),
    ],
)
def test_manager_rejects_unsupported_lifecycle_timeouts(
    field_name: str,
    timeout_seconds: object,
    error_type: type[Exception],
) -> None:
    kwargs = {field_name: timeout_seconds}

    with pytest.raises(error_type, match=field_name):
        MCPServerManager([], **kwargs)  # type: ignore[arg-type]


def test_manager_validates_lifecycle_timeout_assignment() -> None:
    manager = MCPServerManager(
        [],
        connect_timeout_seconds=1.5,
        cleanup_timeout_seconds=None,
    )

    manager.connect_timeout_seconds = None
    manager.cleanup_timeout_seconds = 2.5

    assert manager.connect_timeout_seconds is None
    assert manager.cleanup_timeout_seconds == 2.5
    with pytest.raises(ValueError, match="connect_timeout_seconds"):
        manager.connect_timeout_seconds = 0
    assert manager.connect_timeout_seconds is None


def test_manager_defaults_to_finite_lifecycle_timeouts() -> None:
    manager = MCPServerManager([])

    assert manager.connect_timeout_seconds == 10.0
    assert manager.cleanup_timeout_seconds == 10.0


@pytest.mark.asyncio
@pytest.mark.parametrize("connect_in_parallel", [False, True])
async def test_manager_uses_current_lifecycle_timeouts(
    connect_in_parallel: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = TaskBoundServer()
    observed_timeouts: list[float | None] = []

    async def run_with_timeout(
        func: Callable[[], Awaitable[Any]], timeout_seconds: float | None
    ) -> None:
        observed_timeouts.append(timeout_seconds)
        await func()

    monkeypatch.setattr(manager_module, "_run_with_timeout_in_task", run_with_timeout)
    manager = MCPServerManager(
        [server],
        connect_timeout_seconds=None,
        cleanup_timeout_seconds=None,
        connect_in_parallel=connect_in_parallel,
    )
    manager.connect_timeout_seconds = 1.5
    await manager.connect_all()

    manager.cleanup_timeout_seconds = 2.5
    await manager.cleanup_all()

    assert server.cleaned is True
    assert manager._workers == {}
    assert observed_timeouts == [1.5, 2.5]


@pytest.mark.asyncio
async def test_manager_keeps_connect_and_cleanup_in_same_task() -> None:
    server = TaskBoundServer()

    async with MCPServerManager([server]) as manager:
        assert manager.active_servers == [server]

    assert server.cleaned is True


@pytest.mark.asyncio
async def test_manager_connects_in_worker_tasks_when_parallel() -> None:
    server = TaskBoundServer()

    async with MCPServerManager([server], connect_in_parallel=True) as manager:
        assert manager.active_servers == [server]
        assert server._connect_task is not None
        assert server._connect_task is not asyncio.current_task()

    assert server.cleaned is True


@pytest.mark.asyncio
async def test_manager_serializes_overlapping_parallel_cleanup_calls() -> None:
    server = BlockingCleanupServer()
    manager = MCPServerManager([server], connect_in_parallel=True)
    await manager.connect_all()

    first_cleanup = asyncio.create_task(manager.cleanup_all())
    second_cleanup: asyncio.Task[None] | None = None
    try:
        await asyncio.wait_for(server.cleanup_started.wait(), timeout=TEST_TIMEOUT_SECONDS)
        second_cleanup = asyncio.create_task(manager.cleanup_all())

        server.allow_cleanup.set()
        await asyncio.wait_for(
            asyncio.gather(first_cleanup, second_cleanup), timeout=TEST_TIMEOUT_SECONDS
        )

        assert server.cleanup_calls == 1
        assert manager._workers == {}
        assert manager._connected_servers == set()
    finally:
        server.allow_cleanup.set()
        tasks = [first_cleanup]
        if second_cleanup is not None:
            tasks.append(second_cleanup)
        await asyncio.wait_for(
            asyncio.gather(*tasks, return_exceptions=True), timeout=TEST_TIMEOUT_SECONDS
        )
        await asyncio.wait_for(manager.cleanup_all(), timeout=TEST_TIMEOUT_SECONDS)


@pytest.mark.asyncio
async def test_manager_serializes_parallel_cleanup_and_full_reconnect() -> None:
    server = BlockingCleanupServer()
    manager = MCPServerManager([server], connect_in_parallel=True)
    await manager.connect_all()

    cleanup_task = asyncio.create_task(manager.cleanup_all())
    reconnect_task: asyncio.Task[list[MCPServer]] | None = None
    try:
        await asyncio.wait_for(server.cleanup_started.wait(), timeout=TEST_TIMEOUT_SECONDS)
        reconnect_task = asyncio.create_task(manager.reconnect(failed_only=False))
        await asyncio.sleep(0)

        assert not reconnect_task.done()
        assert server.connect_calls == 1

        server.allow_cleanup.set()
        await asyncio.wait_for(
            asyncio.gather(cleanup_task, reconnect_task), timeout=TEST_TIMEOUT_SECONDS
        )

        assert server.connect_calls == 2
        assert server.cleanup_calls == 1
        assert server.active_generation == 2
        assert manager.active_servers == [server]
        assert manager._connected_servers == {server}
    finally:
        server.allow_cleanup.set()
        tasks: list[asyncio.Task[Any]] = [cleanup_task]
        if reconnect_task is not None:
            tasks.append(reconnect_task)
        await asyncio.wait_for(
            asyncio.gather(*tasks, return_exceptions=True), timeout=TEST_TIMEOUT_SECONDS
        )
        await asyncio.wait_for(manager.cleanup_all(), timeout=TEST_TIMEOUT_SECONDS)


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["connect_all", "reconnect", "cleanup_all"])
@pytest.mark.parametrize("suppress_cancelled_error", [True, False])
async def test_manager_applies_cancellation_policy_while_waiting_for_lifecycle_lock(
    operation: str,
    suppress_cancelled_error: bool,
) -> None:
    server = BlockingCleanupServer()
    manager = MCPServerManager(
        [server],
        connect_in_parallel=True,
        suppress_cancelled_error=suppress_cancelled_error,
    )
    await manager.connect_all()

    lock_owner = asyncio.create_task(manager.cleanup_all())
    waiter: asyncio.Task[Any] | None = None
    try:
        await asyncio.wait_for(server.cleanup_started.wait(), timeout=TEST_TIMEOUT_SECONDS)
        if operation == "connect_all":
            waiter = asyncio.create_task(manager.connect_all())
        elif operation == "reconnect":
            waiter = asyncio.create_task(manager.reconnect(failed_only=False))
        else:
            waiter = asyncio.create_task(manager.cleanup_all())
        await asyncio.sleep(0)

        assert not waiter.done()
        waiter.cancel()
        result = await asyncio.wait_for(
            asyncio.gather(waiter, return_exceptions=True), timeout=TEST_TIMEOUT_SECONDS
        )

        if suppress_cancelled_error:
            if operation == "cleanup_all":
                assert result[0] is None
            else:
                assert result[0] == [server]
        else:
            assert isinstance(result[0], asyncio.CancelledError)
    finally:
        server.allow_cleanup.set()
        tasks: list[asyncio.Task[Any]] = [lock_owner]
        if waiter is not None:
            tasks.append(waiter)
        await asyncio.wait_for(
            asyncio.gather(*tasks, return_exceptions=True), timeout=TEST_TIMEOUT_SECONDS
        )
        await asyncio.wait_for(manager.cleanup_all(), timeout=TEST_TIMEOUT_SECONDS)


@pytest.mark.asyncio
@pytest.mark.parametrize("suppress_cancelled_error", [True, False])
async def test_manager_retains_parallel_cleanup_worker_after_caller_cancellation(
    suppress_cancelled_error: bool,
) -> None:
    server = BlockingCleanupServer()
    manager = MCPServerManager(
        [server],
        connect_in_parallel=True,
        suppress_cancelled_error=suppress_cancelled_error,
    )
    await manager.connect_all()

    original_worker = manager._workers[server]
    cleanup_task = asyncio.create_task(manager.cleanup_all())
    connect_task: asyncio.Task[list[MCPServer]] | None = None
    try:
        await asyncio.wait_for(server.cleanup_started.wait(), timeout=TEST_TIMEOUT_SECONDS)
        cleanup_task.cancel()
        cleanup_result = await asyncio.wait_for(
            asyncio.gather(cleanup_task, return_exceptions=True),
            timeout=TEST_TIMEOUT_SECONDS,
        )

        if suppress_cancelled_error:
            assert cleanup_result[0] is None
        else:
            assert isinstance(cleanup_result[0], asyncio.CancelledError)
        assert manager._workers[server] is original_worker
        assert not original_worker.is_done

        connect_task = asyncio.create_task(manager.connect_all())
        await asyncio.sleep(0)

        assert not connect_task.done()
        assert manager._workers[server] is original_worker
        assert server.connect_calls == 1

        server.allow_cleanup.set()
        await asyncio.wait_for(connect_task, timeout=TEST_TIMEOUT_SECONDS)

        assert original_worker.is_done
        assert manager._workers[server] is not original_worker
        assert manager._connected_servers == {server}
        assert manager.active_servers == [server]
        assert manager.failed_servers == []
        assert manager.errors == {}
        assert server.connect_calls == 2
        assert server.cleanup_calls == 1
        assert server.active_generation == 2
    finally:
        server.allow_cleanup.set()
        tasks: list[asyncio.Task[Any]] = [cleanup_task]
        if connect_task is not None:
            tasks.append(connect_task)
        await asyncio.wait_for(
            asyncio.gather(*tasks, return_exceptions=True), timeout=TEST_TIMEOUT_SECONDS
        )
        await asyncio.wait_for(manager.cleanup_all(), timeout=TEST_TIMEOUT_SECONDS)


@pytest.mark.asyncio
async def test_manager_discards_parallel_cleanup_worker_after_cancelled_caller() -> None:
    server = BlockingCleanupServer()
    manager = MCPServerManager([server], connect_in_parallel=True)
    await manager.connect_all()

    original_worker = manager._workers[server]
    cleanup_task = asyncio.create_task(manager.cleanup_all())
    try:
        await asyncio.wait_for(server.cleanup_started.wait(), timeout=TEST_TIMEOUT_SECONDS)
        cleanup_task.cancel()
        cleanup_result = await asyncio.wait_for(
            asyncio.gather(cleanup_task, return_exceptions=True), timeout=TEST_TIMEOUT_SECONDS
        )
        assert cleanup_result[0] is None

        assert manager._workers[server] is original_worker
        assert not original_worker.is_done

        server.allow_cleanup.set()
        await asyncio.wait_for(asyncio.shield(original_worker._task), timeout=TEST_TIMEOUT_SECONDS)
        await asyncio.sleep(0)

        assert manager._workers == {}
        assert manager._connected_servers == set()
    finally:
        server.allow_cleanup.set()
        await asyncio.wait_for(
            asyncio.gather(cleanup_task, return_exceptions=True), timeout=TEST_TIMEOUT_SECONDS
        )
        await asyncio.wait_for(manager.cleanup_all(), timeout=TEST_TIMEOUT_SECONDS)


@pytest.mark.asyncio
async def test_manager_preserves_cleanup_failure_after_cancelled_retry() -> None:
    server = BlockingCleanupFailureServer()
    manager = MCPServerManager([server], connect_in_parallel=True)
    await manager.connect_all()

    first_retry = asyncio.create_task(manager.reconnect())
    second_retry: asyncio.Task[list[MCPServer]] | None = None
    try:
        await asyncio.wait_for(server.cleanup_started.wait(), timeout=TEST_TIMEOUT_SECONDS)
        first_retry.cancel()
        assert await asyncio.wait_for(first_retry, timeout=TEST_TIMEOUT_SECONDS) == []

        second_retry = asyncio.create_task(manager.reconnect())
        await asyncio.sleep(0)
        assert not second_retry.done()

        server.allow_cleanup.set()
        assert await asyncio.wait_for(second_retry, timeout=TEST_TIMEOUT_SECONDS) == []

        assert server.connect_calls == 1
        assert server.cleanup_calls == 1
        assert manager.active_servers == []
        assert manager.failed_servers == [server]
        assert str(manager.errors[server]) == "cleanup failed"
        worker = manager._workers[server]
        assert worker.is_done
        assert str(worker.cleanup_error) == "cleanup failed"

        assert await asyncio.wait_for(manager.connect_all(), timeout=TEST_TIMEOUT_SECONDS) == []
        assert server.connect_calls == 1
    finally:
        server.allow_cleanup.set()
        tasks: list[asyncio.Task[Any]] = [first_retry]
        if second_retry is not None:
            tasks.append(second_retry)
        await asyncio.wait_for(
            asyncio.gather(*tasks, return_exceptions=True), timeout=TEST_TIMEOUT_SECONDS
        )
        await asyncio.wait_for(manager.cleanup_all(), timeout=TEST_TIMEOUT_SECONDS)


@pytest.mark.asyncio
async def test_manager_bounds_wait_for_stopping_parallel_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run_without_internal_timeout(
        func: Callable[[], Awaitable[Any]], timeout_seconds: float | None
    ) -> None:
        del timeout_seconds
        await func()

    monkeypatch.setattr(manager_module, "_run_with_timeout_in_task", run_without_internal_timeout)
    server = BlockingCleanupServer()
    manager = MCPServerManager(
        [server],
        connect_in_parallel=True,
        cleanup_timeout_seconds=0.05,
    )
    await manager.connect_all()

    original_worker = manager._workers[server]
    try:
        await asyncio.wait_for(manager.cleanup_all(), timeout=TEST_TIMEOUT_SECONDS)

        assert isinstance(manager.errors[server], asyncio.TimeoutError)
        assert manager._workers[server] is original_worker
        assert not original_worker.is_done

        assert await asyncio.wait_for(manager.connect_all(), timeout=TEST_TIMEOUT_SECONDS) == []

        assert isinstance(manager.errors[server], asyncio.TimeoutError)
        assert manager._workers[server] is original_worker
        assert server.connect_calls == 1
    finally:
        server.allow_cleanup.set()
        await asyncio.wait_for(asyncio.shield(original_worker._task), timeout=TEST_TIMEOUT_SECONDS)
        await asyncio.sleep(0)
        await asyncio.wait_for(manager.cleanup_all(), timeout=TEST_TIMEOUT_SECONDS)

    assert manager._workers == {}
    assert manager._connected_servers == set()
    assert server.cleanup_calls == 1


@pytest.mark.asyncio
async def test_cross_task_cleanup_raises_without_manager() -> None:
    server = TaskBoundServer()

    connect_task = asyncio.create_task(server.connect())
    await connect_task

    with pytest.raises(RuntimeError, match="cancel scope"):
        await server.cleanup()


@pytest.mark.asyncio
async def test_manager_reconnect_failed_only() -> None:
    server = FlakyServer(failures=1)

    async with MCPServerManager([server]) as manager:
        assert manager.active_servers == []
        assert manager.failed_servers == [server]

        await manager.reconnect()
        assert manager.active_servers == [server]
        assert manager.failed_servers == []


@pytest.mark.asyncio
@pytest.mark.parametrize("restart_all", [False, True], ids=["shutdown", "full-reconnect"])
async def test_manager_unwinds_sequential_connections_after_failed_only_reconnect(
    restart_all: bool,
) -> None:
    live: list[MCPServer] = []
    first, second = StackServer(live, failures=1), StackServer(live)
    async with MCPServerManager([first, second]) as manager:
        assert manager.active_servers == [second]
        assert await manager.reconnect() == [first, second]
        assert live == [second, first]
        if restart_all:
            assert await manager.reconnect(failed_only=False) == [first, second]
            assert live == [first, second]

    assert live == []
    assert manager.errors == {}
    assert manager.active_servers == []


@pytest.mark.asyncio
@pytest.mark.parametrize("keep_open", [False, True])
async def test_manager_unwinds_after_only_one_failed_server_recovers(keep_open: bool) -> None:
    live: list[MCPServer] = []
    first = StackServer(live, failures=1)
    second = StackServer(live)
    third = StackServer(live, failures=2, keep_open_on_failure=keep_open)
    async with MCPServerManager([first, second, third]) as manager:
        assert manager.active_servers == [second]
        assert await manager.reconnect() == [first, second]
        assert manager.failed_servers == [third]
        error = manager.errors[third]

    assert live == []
    assert manager.errors == {third: error}


@pytest.mark.asyncio
async def test_manager_unwinds_after_strict_retry_stops_early() -> None:
    live: list[MCPServer] = []
    first, second = StackServer(live, failures=1), StackServer(live)
    third, fourth = StackServer(live, failures=2), StackServer(live, failures=1)
    async with MCPServerManager([first, second, third, fourth]) as manager:
        manager.strict = True
        with pytest.raises(RuntimeError, match="connect failed"):
            await manager.reconnect()
        assert manager.active_servers == [first, second]
        assert manager.failed_servers == [third, fourth]
        errors = manager.errors

    assert live == []
    assert manager.errors == errors


@pytest.mark.asyncio
async def test_manager_preserves_partial_connection_order_after_connect_all_retry() -> None:
    live: list[MCPServer] = []
    first = StackServer(live, failures=1, keep_open_on_failure=True)
    second = StackServer(live)
    async with MCPServerManager([first, second]) as manager:
        assert manager.active_servers == [second]
        assert await manager.connect_all() == [second]
        assert live == [first, second]

    assert live == []
    assert str(manager.errors[first]) == "Connection is already open"
    assert manager.active_servers == []


@pytest.mark.asyncio
async def test_manager_preserves_cleanup_order_after_unattempted_strict_retry() -> None:
    live: list[MCPServer] = []
    first, second = StackServer(live, failures=2), StackServer(live, failures=1)
    async with MCPServerManager([first, second]) as manager:
        assert manager.active_servers == []
        manager.strict = True
        with pytest.raises(RuntimeError, match="connect failed"):
            await manager.connect_all()
        manager.strict = False

        assert await manager.reconnect() == [first]
        assert await manager.connect_all() == [first, second]
        assert live == [first, second]

    assert live == []
    assert manager.errors == {}


@pytest.mark.asyncio
async def test_manager_preserves_cleanup_order_after_cleanup_releases_then_raises() -> None:
    live: list[MCPServer] = []

    class FailsOnceAfterClosing(StackServer):
        fail_cleanup = True

        async def cleanup(self) -> None:
            await super().cleanup()
            if self.fail_cleanup:
                self.fail_cleanup = False
                raise RuntimeError("Cleanup failed after closing")

    first, second = StackServer(live, failures=1), FailsOnceAfterClosing(live)
    async with MCPServerManager([first, second]) as manager:
        assert manager.active_servers == [second]
        await manager.cleanup_all()
        assert live == []
        assert str(manager.errors[second]) == "Cleanup failed after closing"

        assert await manager.reconnect() == [first]
        assert await manager.connect_all() == [first, second]
        assert live == [first, second]

    assert live == []
    assert manager.errors == {}


@pytest.mark.asyncio
async def test_failed_servers_snapshot_mutation_does_not_suppress_reconnect() -> None:
    server = FlakyServer(failures=1)

    async with MCPServerManager([server]) as manager:
        failed_servers = manager.failed_servers
        failed_servers.clear()

        assert manager.failed_servers == [server]

        await manager.reconnect(failed_only=True)

        assert server.connect_calls == 2
        assert manager.active_servers == [server]
        assert manager.failed_servers == []


@pytest.mark.asyncio
async def test_errors_snapshot_mutation_does_not_erase_diagnostics() -> None:
    server = FlakyServer(failures=1)

    async with MCPServerManager([server]) as manager:
        original_error = manager.errors[server]
        errors = manager.errors
        errors.clear()
        errors[server] = RuntimeError("replacement error")

        assert manager.errors == {server: original_error}


@pytest.mark.asyncio
@pytest.mark.parametrize("connect_in_parallel", [False, True])
async def test_manager_reconnect_cleans_partial_failure_before_retry(
    connect_in_parallel: bool,
) -> None:
    healthy_server = CleanupAwareServer()
    failed_server = PartialFailureServer()
    manager = MCPServerManager(
        [healthy_server, failed_server], connect_in_parallel=connect_in_parallel
    )
    try:
        await manager.connect_all()

        assert manager.active_servers == [healthy_server]
        assert manager.failed_servers == [failed_server]

        await manager.reconnect()

        assert manager.active_servers == [healthy_server, failed_server]
        assert manager.failed_servers == []
        assert failed_server not in manager.errors
        assert failed_server.connect_calls == 2
        assert failed_server.cleanup_calls == 1
        assert failed_server.resource_open is True
        assert healthy_server.connect_calls == 1
        assert healthy_server.cleanup_calls == 0
    finally:
        await manager.cleanup_all()


@pytest.mark.asyncio
@pytest.mark.parametrize("connect_in_parallel", [False, True])
@pytest.mark.parametrize("failed_only", [True, False])
async def test_manager_reconnect_does_not_retry_after_cleanup_failure(
    connect_in_parallel: bool,
    failed_only: bool,
) -> None:
    server = PartialFailureServer(fail_cleanup=True)
    manager = MCPServerManager([server], connect_in_parallel=connect_in_parallel)

    await manager.connect_all()
    await manager.reconnect(failed_only=failed_only)

    assert manager.active_servers == []
    assert manager.failed_servers == [server]
    assert server.connect_calls == 1
    assert server.cleanup_calls == 1
    assert server.resource_open is True
    assert str(manager.errors[server]) == "cleanup failed"
    if connect_in_parallel:
        worker = manager._workers[server]
        assert worker.is_done
        assert str(worker.cleanup_error) == "cleanup failed"
    else:
        assert manager._workers == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("error_type", [RuntimeError, asyncio.CancelledError])
async def test_full_reconnect_preserves_live_handle_until_cleanup_succeeds(
    error_type: type[BaseException],
) -> None:
    first, dirty, last = CleanupAwareServer(), HandleCountingServer(), CleanupAwareServer()
    manager = MCPServerManager([first, dirty, last], strict=True)
    error = error_type("cleanup failed")
    async with manager:
        dirty.cleanup_error = error
        assert await manager.reconnect(failed_only=False) == [first, last]
        assert manager.failed_servers == [dirty]
        assert manager.errors == {dirty: error}
        assert dirty.live_handles == 1
        assert first.connect_calls == last.connect_calls == 2

        dirty.cleanup_error = None
        assert await manager.reconnect() == [first, dirty, last]
        assert manager.failed_servers == []
        assert manager.errors == {}
        assert dirty.connect_calls == 2
        assert dirty.live_handles == 1
        assert first.connect_calls == last.connect_calls == 2
    assert dirty.live_handles == 0


@pytest.mark.asyncio
async def test_full_reconnect_keeps_retry_order_when_cleanup_is_cancelled() -> None:
    events: list[tuple[str, MCPServer]] = []

    class OrderedServer(HandleCountingServer):
        async def connect(self) -> None:
            events.append(("connect", self))
            await super().connect()

        async def cleanup(self) -> None:
            events.append(("cleanup", self))
            await super().cleanup()

    cancelled, first, last = OrderedServer(), OrderedServer(), OrderedServer()
    manager = MCPServerManager([cancelled, first, last], suppress_cancelled_error=False)
    first_error, last_error = RuntimeError("first"), RuntimeError("last")
    async with manager:
        first.cleanup_error, last.cleanup_error = first_error, last_error
        cancelled.cleanup_error = asyncio.CancelledError()
        try:
            with pytest.raises(asyncio.CancelledError):
                await manager.reconnect(failed_only=False)
            assert manager.failed_servers == [first, last]
            assert manager.errors == {first: first_error, last: last_error}
        finally:
            cancelled.cleanup_error = first.cleanup_error = last.cleanup_error = None
        events.clear()
        await manager.reconnect()
        assert events == [
            ("cleanup", last),
            ("cleanup", first),
            ("connect", first),
            ("connect", last),
        ]


@pytest.mark.asyncio
async def test_parallel_full_reconnect_keeps_earlier_failure_when_cleanup_is_cancelled() -> None:
    cancelled, dirty = HandleCountingServer(), HandleCountingServer()
    manager = MCPServerManager(
        [cancelled, dirty], suppress_cancelled_error=False, connect_in_parallel=True
    )
    error = RuntimeError("cleanup failed")
    async with manager:
        dirty.cleanup_error = error
        cancelled.cleanup_error = asyncio.CancelledError()
        try:
            with pytest.raises(asyncio.CancelledError):
                await manager.reconnect(failed_only=False)
            assert manager.failed_servers == [dirty]
            assert manager.errors == {dirty: error}
            assert dirty.connect_calls == 1
        finally:
            cancelled.cleanup_error = dirty.cleanup_error = None
            manager.suppress_cancelled_error = True


@pytest.mark.asyncio
async def test_full_reconnect_preserves_strict_parallel_cleanup_error() -> None:
    dirty, healthy = HandleCountingServer(), CleanupAwareServer()
    manager = MCPServerManager([dirty, healthy], strict=True, connect_in_parallel=True)
    error = RuntimeError("cleanup failed")
    async with manager:
        dirty.cleanup_error = error
        with pytest.raises(RuntimeError, match="cleanup failed") as raised:
            await manager.reconnect(failed_only=False)
        assert raised.value is error
        assert manager.active_servers == [healthy]
        assert manager.failed_servers == [dirty]
        assert manager.errors == {dirty: error}
        assert dirty.connect_calls == 1
        assert healthy.connect_calls == 2


@pytest.mark.asyncio
async def test_full_reconnect_keeps_cleanup_failure_on_strict_connect_error() -> None:
    first, dirty = FlakyServer(failures=0), HandleCountingServer()
    manager = MCPServerManager([first, dirty], strict=True)
    error = RuntimeError("cleanup failed")
    async with manager:
        dirty.cleanup_error = error
        first.failures_remaining = 1
        with pytest.raises(RuntimeError, match="connect failed") as raised:
            await manager.reconnect(failed_only=False)
        assert manager.active_servers == []
        assert manager.failed_servers == [first, dirty]
        assert manager.errors == {first: raised.value, dirty: error}

        dirty.cleanup_error = None
        assert await manager.reconnect() == [first, dirty]
        assert manager.failed_servers == []
        assert manager.errors == {}


@pytest.mark.asyncio
async def test_manager_reconnect_deduplicates_failures() -> None:
    server = FlakyServer(failures=2)

    async with MCPServerManager([server], connect_in_parallel=True) as manager:
        assert manager.active_servers == []
        assert manager.failed_servers == [server]
        assert server.connect_calls == 1

        await manager.reconnect()
        assert manager.active_servers == []
        assert manager.failed_servers == [server]
        assert server.connect_calls == 2

        await manager.reconnect()
        assert manager.active_servers == [server]
        assert manager.failed_servers == []
        assert server.connect_calls == 3


@pytest.mark.asyncio
async def test_manager_connect_all_retries_all_servers() -> None:
    server = FlakyServer(failures=1)
    manager = MCPServerManager([server])
    try:
        await manager.connect_all()
        assert manager.active_servers == []
        assert manager.failed_servers == [server]
        assert server.connect_calls == 1

        await manager.connect_all()
        assert manager.active_servers == [server]
        assert manager.failed_servers == []
        assert server.connect_calls == 2
    finally:
        await manager.cleanup_all()


@pytest.mark.asyncio
async def test_manager_connect_all_is_idempotent() -> None:
    server = CleanupAwareServer()

    async with MCPServerManager([server]) as manager:
        assert server.connect_calls == 1
        await manager.connect_all()


@pytest.mark.asyncio
async def test_manager_reconnect_all_avoids_duplicate_connections() -> None:
    server = CleanupAwareServer()

    async with MCPServerManager([server]) as manager:
        assert server.connect_calls == 1
        await manager.reconnect(failed_only=False)


@pytest.mark.asyncio
async def test_manager_strict_reconnect_refreshes_active_servers() -> None:
    server_a = FlakyServer(failures=1)
    server_b = FlakyServer(failures=2)

    async with MCPServerManager([server_a, server_b]) as manager:
        assert manager.active_servers == []

        manager.strict = True
        with pytest.raises(RuntimeError, match="connect failed"):
            await manager.reconnect()

        assert manager.active_servers == [server_a]
        assert manager.failed_servers == [server_b]


@pytest.mark.asyncio
async def test_manager_strict_connect_preserves_existing_active_servers() -> None:
    connected_server = TaskBoundServer()
    failing_server = FlakyServer(failures=2)
    manager = MCPServerManager([connected_server, failing_server])
    try:
        await manager.connect_all()
        assert manager.active_servers == [connected_server]
        assert manager.failed_servers == [failing_server]

        manager.strict = True
        with pytest.raises(RuntimeError, match="connect failed"):
            await manager.connect_all()

        assert manager.active_servers == [connected_server]
        assert manager.failed_servers == [failing_server]
    finally:
        await manager.cleanup_all()


@pytest.mark.asyncio
async def test_manager_strict_connect_cleans_up_connected_servers() -> None:
    connected_server = TaskBoundServer()
    failing_server = FlakyServer(failures=1)
    manager = MCPServerManager([connected_server, failing_server], strict=True)

    with pytest.raises(RuntimeError, match="connect failed"):
        await manager.connect_all()

    assert connected_server.cleaned is True
    assert manager.active_servers == []


@pytest.mark.asyncio
async def test_manager_strict_connect_cleans_up_failed_server() -> None:
    failing_server = FailingTaskBoundServer()
    manager = MCPServerManager([failing_server], strict=True)

    with pytest.raises(RuntimeError, match="connect failed"):
        await manager.connect_all()

    assert failing_server.cleaned is True


@pytest.mark.asyncio
async def test_manager_strict_connect_parallel_cleans_up_failed_server() -> None:
    failing_server = FailingTaskBoundServer()
    manager = MCPServerManager([failing_server], strict=True, connect_in_parallel=True)

    with pytest.raises(RuntimeError, match="connect failed"):
        await manager.connect_all()

    assert failing_server.cleaned is True


@pytest.mark.asyncio
async def test_manager_strict_connect_parallel_cleans_up_workers() -> None:
    connected_server = TaskBoundServer()
    failing_server = FailingTaskBoundServer()
    manager = MCPServerManager(
        [connected_server, failing_server], strict=True, connect_in_parallel=True
    )

    with pytest.raises(RuntimeError, match="connect failed"):
        await manager.connect_all()

    assert connected_server.cleaned is True
    assert failing_server.cleaned is True
    assert manager._workers == {}


@pytest.mark.asyncio
async def test_manager_parallel_cleanup_retains_worker_outcome_on_failure() -> None:
    server = CleanupFailingServer()
    manager = MCPServerManager([server], connect_in_parallel=True)
    await manager.connect_all()
    await manager.cleanup_all()

    worker = manager._workers[server]
    assert worker.is_done
    assert str(worker.cleanup_error) == "cleanup failed"
    assert server not in manager._connected_servers


@pytest.mark.asyncio
async def test_manager_parallel_cleanup_retains_worker_after_error() -> None:
    class HangingCleanupWorker:
        def __init__(self) -> None:
            self.cleanup_calls = 0
            self.error = RuntimeError("cleanup failed")

        @property
        def is_done(self) -> bool:
            return self.cleanup_calls > 0

        @property
        def cleanup_error(self) -> BaseException | None:
            return self.error if self.is_done else None

        async def cleanup(self, timeout_seconds: float | None) -> None:
            self.cleanup_calls += 1
            raise self.error

    server = FlakyServer(failures=0)
    manager = MCPServerManager([server], connect_in_parallel=True)
    manager._workers[server] = cast(Any, HangingCleanupWorker())

    await manager.cleanup_all()

    assert manager._workers[server].cleanup_error is not None


@pytest.mark.asyncio
async def test_manager_parallel_suppresses_cancelled_error_in_strict_mode() -> None:
    server = CancelledServer()
    manager = MCPServerManager([server], connect_in_parallel=True, strict=True)
    try:
        await manager.connect_all()
        assert manager.active_servers == []
        assert manager.failed_servers == [server]
    finally:
        await manager.cleanup_all()


@pytest.mark.asyncio
async def test_manager_parallel_propagates_cancelled_error_when_unsuppressed() -> None:
    server = CancelledServer()
    manager = MCPServerManager([server], connect_in_parallel=True, suppress_cancelled_error=False)
    try:
        with pytest.raises(asyncio.CancelledError):
            await manager.connect_all()
    finally:
        await manager.cleanup_all()


@pytest.mark.asyncio
async def test_manager_sequential_propagates_base_exception() -> None:
    server = FatalTaskBoundServer()
    manager = MCPServerManager([server])

    with pytest.raises(FatalError, match="fatal connect failed"):
        await manager.connect_all()

    assert server.cleaned is True
    assert manager.failed_servers == [server]


@pytest.mark.asyncio
async def test_manager_parallel_propagates_base_exception() -> None:
    server = FatalTaskBoundServer()
    manager = MCPServerManager([server], connect_in_parallel=True)

    with pytest.raises(FatalError, match="fatal connect failed"):
        await manager.connect_all()

    assert server.cleaned is True
    assert manager._workers == {}


@pytest.mark.asyncio
async def test_manager_parallel_prefers_cancelled_error_when_unsuppressed() -> None:
    cancelled_server = CancelledServer()
    fatal_server = FatalTaskBoundServer()
    manager = MCPServerManager(
        [fatal_server, cancelled_server],
        connect_in_parallel=True,
        suppress_cancelled_error=False,
    )
    try:
        with pytest.raises(asyncio.CancelledError):
            await manager.connect_all()
    finally:
        await manager.cleanup_all()


@pytest.mark.asyncio
async def test_manager_cleanup_runs_on_cancelled_error_during_connect() -> None:
    server = CleanupAwareServer()
    cancelled_server = CancelledServer()
    manager = MCPServerManager(
        [server, cancelled_server],
        suppress_cancelled_error=False,
    )
    try:
        with pytest.raises(asyncio.CancelledError):
            await manager.connect_all()
        assert server.cleanup_calls == 1
        # The cancelled server must be recorded and cleaned by connect_all()'s
        # failure path — callers cannot rely on a later cleanup_all() because
        # `async with` never reaches __aexit__ when __aenter__ raises.
        assert cancelled_server in manager.failed_servers
        assert cancelled_server.cleanup_calls == 1
        assert cancelled_server.resource_open is False
    finally:
        await manager.cleanup_all()


@pytest.mark.asyncio
async def test_manager_async_with_cleans_cancelled_server_when_unsuppressed() -> None:
    server = CleanupAwareServer()
    cancelled_server = CancelledServer()

    with pytest.raises(asyncio.CancelledError):
        async with MCPServerManager(
            [server, cancelled_server],
            suppress_cancelled_error=False,
        ):
            raise AssertionError("context body should not run when connect raises")

    assert server.cleanup_calls == 1
    assert cancelled_server.cleanup_calls == 1
    assert cancelled_server.resource_open is False


def test_manager_accepts_one_shot_iterables() -> None:
    server_a = FlakyServer(failures=0)
    server_b = FlakyServer(failures=0)

    manager = MCPServerManager(iter([server_a, server_b]))

    assert manager.all_servers == [server_a, server_b]
    assert manager.active_servers == [server_a, server_b]


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["connect_all", "reconnect"])
async def test_manager_lifecycle_results_do_not_mutate_active_servers(operation: str) -> None:
    server = FlakyServer(failures=0)
    manager = MCPServerManager([server])

    if operation == "reconnect":
        await manager.connect_all()

    active_servers = await getattr(manager, operation)()
    active_servers.clear()

    assert manager.active_servers == [server]


@pytest.mark.asyncio
async def test_manager_connects_servers_from_a_one_shot_iterable() -> None:
    server_a = CleanupAwareServer()
    server_b = CleanupAwareServer()

    async with MCPServerManager(server for server in (server_a, server_b)) as manager:
        assert manager.active_servers == [server_a, server_b]
        assert server_a.connect_calls == 1
        assert server_b.connect_calls == 1


@pytest.mark.asyncio
async def test_manager_restores_one_shot_iterable_servers_after_a_failed_connect() -> None:
    server = FlakyServer(failures=1)

    manager = MCPServerManager(iter([server]), strict=True, drop_failed_servers=False)

    with pytest.raises(RuntimeError):
        await manager.connect_all()

    # drop_failed_servers=False keeps failed servers active, so the restored list must match
    # what an equivalent list argument produces.
    assert manager.active_servers == [server]


@pytest.mark.asyncio
async def test_worker_task_cancellation_stops_worker_and_fails_caller() -> None:
    # This test pins an exact cancellation boundary: a connect that hangs until the
    # worker task itself is cancelled. The scripted utilities cannot model a worker
    # task receiving an external cancel, so a local double is used here.
    class HangingConnectServer:
        def __init__(self) -> None:
            self.connect_started = asyncio.Event()

        async def connect(self) -> None:
            self.connect_started.set()
            await asyncio.sleep(3600)

        async def cleanup(self) -> None:
            return None

    server = HangingConnectServer()
    worker = manager_module._ServerWorker(cast(Any, server), lambda: None)

    caller = asyncio.create_task(worker.connect(timeout_seconds=None))
    await asyncio.wait_for(server.connect_started.wait(), timeout=TEST_TIMEOUT_SECONDS)

    worker._task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(caller, timeout=TEST_TIMEOUT_SECONDS)

    assert worker._task.done()
    assert worker._task.cancelled()


@pytest.mark.asyncio
async def test_worker_survives_server_raised_cancelled_error_and_serves_next_command() -> None:
    # This test pins the CancelledServer contract: a server raising CancelledError on
    # its own must reach the caller through the command future without ending the
    # worker, because later lifecycle commands still rely on that worker.
    class SelfCancellingThenOkServer:
        def __init__(self) -> None:
            self.connect_calls = 0

        async def connect(self) -> None:
            self.connect_calls += 1
            if self.connect_calls == 1:
                raise asyncio.CancelledError()

        async def cleanup(self) -> None:
            return None

    server = SelfCancellingThenOkServer()
    worker = manager_module._ServerWorker(cast(Any, server), lambda: None)

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(worker.connect(timeout_seconds=None), timeout=TEST_TIMEOUT_SECONDS)

    assert not worker.is_done

    await asyncio.wait_for(worker.connect(timeout_seconds=None), timeout=TEST_TIMEOUT_SECONDS)
    assert server.connect_calls == 2

    await asyncio.wait_for(worker.cleanup(timeout_seconds=None), timeout=TEST_TIMEOUT_SECONDS)
    assert worker.is_done


@pytest.mark.asyncio
async def test_worker_cancel_settles_commands_queued_behind_the_in_flight_one() -> None:
    # An external cancel ends the worker, so commands still queued behind the
    # in-flight one will never run. Their futures must be settled on the way out,
    # or the callers awaiting those futures hang forever.
    class BlockingConnectServer:
        def __init__(self) -> None:
            self.connect_started = asyncio.Event()
            self.cleanup_calls = 0

        async def connect(self) -> None:
            self.connect_started.set()
            await asyncio.sleep(3600)

        async def cleanup(self) -> None:
            self.cleanup_calls += 1

    server = BlockingConnectServer()
    worker = manager_module._ServerWorker(cast(Any, server), lambda: None)

    connect_caller = asyncio.create_task(worker.connect(timeout_seconds=None))
    await asyncio.wait_for(server.connect_started.wait(), timeout=TEST_TIMEOUT_SECONDS)
    cleanup_caller = asyncio.create_task(worker.cleanup(timeout_seconds=None))
    await asyncio.sleep(0)

    worker._task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(cleanup_caller, timeout=TEST_TIMEOUT_SECONDS)
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(connect_caller, timeout=TEST_TIMEOUT_SECONDS)

    assert worker._task.done()
    assert worker._task.cancelled()


@pytest.mark.asyncio
async def test_worker_cancel_cleans_up_partially_acquired_connection() -> None:
    # An external cancel during a blocking connect must not leak the partially
    # acquired connection: the worker owns it and is the only task allowed to
    # clean it up, so the cleanup has to run in that task before the worker
    # terminates.
    class BlockingPartialConnectServer(TaskBoundServer):
        def __init__(self) -> None:
            super().__init__()
            self.connect_started = asyncio.Event()
            self.cleanup_calls = 0

        async def connect(self) -> None:
            self._connect_task = asyncio.current_task()
            self.connect_started.set()
            await asyncio.sleep(3600)

        async def cleanup(self) -> None:
            self.cleanup_calls += 1
            await super().cleanup()

    server = BlockingPartialConnectServer()
    manager = MCPServerManager([server], connect_in_parallel=True)

    connect_all = asyncio.create_task(manager.connect_all())
    await asyncio.wait_for(server.connect_started.wait(), timeout=TEST_TIMEOUT_SECONDS)
    manager._workers[server]._task.cancel()
    await asyncio.wait_for(connect_all, timeout=TEST_TIMEOUT_SECONDS)

    assert server.cleaned is True
    assert server.cleanup_calls == 1
    await asyncio.wait_for(manager.cleanup_all(), timeout=TEST_TIMEOUT_SECONDS)
    assert server.cleanup_calls == 1


@pytest.mark.asyncio
async def test_worker_emergency_cleanup_uses_the_cleanup_timeout() -> None:
    # An external cancel during a connect must bound the emergency cleanup by
    # the manager cleanup timeout, not by the interrupted connect command's own
    # timeout: when connect_timeout_seconds is None the command carries no
    # bound, and an unbounded emergency cleanup can hang the worker (and loop
    # shutdown) forever, while a shorter connect timeout could cut a legitimate
    # cleanup short.
    class HangingCleanupServer:
        def __init__(self) -> None:
            self.connect_started = asyncio.Event()
            self.cleanup_started = asyncio.Event()
            self.cleanup_cancelled = False

        async def connect(self) -> None:
            self.connect_started.set()
            await asyncio.sleep(3600)

        async def cleanup(self) -> None:
            self.cleanup_started.set()
            try:
                await asyncio.sleep(3600)
            except asyncio.CancelledError:
                self.cleanup_cancelled = True
                raise

    server = HangingCleanupServer()
    worker = manager_module._ServerWorker(cast(Any, server), lambda: 0.2)

    caller = asyncio.create_task(worker.connect(timeout_seconds=None))
    await asyncio.wait_for(server.connect_started.wait(), timeout=TEST_TIMEOUT_SECONDS)
    worker._task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(caller, timeout=TEST_TIMEOUT_SECONDS)
    # the caller settles only after the emergency cleanup is bounded and done,
    # so the worker must already be terminated here; awaiting a cancelled task
    # would re-raise CancelledError in the test task instead
    assert worker._task.done()
    assert worker._task.cancelled()
    assert server.cleanup_started.is_set()
    assert server.cleanup_cancelled is True
    assert isinstance(worker.cleanup_error, asyncio.TimeoutError)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["raise", "timeout"])
async def test_manager_reconnect_does_not_retry_after_failed_emergency_cleanup(
    mode: str,
) -> None:
    # A manager-level regression for the emergency cleanup result: an external
    # cancel during a partially started connect runs the emergency cleanup in
    # the worker task, and when that cleanup raises or times out the failure
    # must reach the existing cleanup result mechanism. The done callback then
    # keeps the worker instead of discarding it, a later reconnect surfaces the
    # failure in manager errors, and the still-uncleaned server is never
    # started again as a second connection.
    class EmergencyCleanupFailingServer(TaskBoundServer):
        def __init__(self, mode: str) -> None:
            super().__init__()
            self.connect_started = asyncio.Event()
            self.mode = mode
            self.connect_calls = 0
            self.cleanup_calls = 0

        async def connect(self) -> None:
            self._connect_task = asyncio.current_task()
            self.connect_calls += 1
            self.connect_started.set()
            await asyncio.sleep(3600)

        async def cleanup(self) -> None:
            self.cleanup_calls += 1
            await super().cleanup()
            if self.mode == "raise":
                raise RuntimeError("emergency cleanup failed")
            await asyncio.sleep(3600)

    server = EmergencyCleanupFailingServer(mode)
    manager = MCPServerManager([server], connect_in_parallel=True, cleanup_timeout_seconds=0.2)

    connect_all = asyncio.create_task(manager.connect_all())
    await asyncio.wait_for(server.connect_started.wait(), timeout=TEST_TIMEOUT_SECONDS)
    manager._workers[server]._task.cancel()
    await asyncio.wait_for(connect_all, timeout=TEST_TIMEOUT_SECONDS)

    assert server.connect_calls == 1
    assert server.cleanup_calls == 1

    await manager.reconnect()

    assert server.connect_calls == 1
    assert manager.failed_servers == [server]
    assert manager.active_servers == []
    if mode == "raise":
        assert str(manager.errors[server]) == "emergency cleanup failed"
    else:
        assert isinstance(manager.errors[server], asyncio.TimeoutError)
    worker = manager._workers[server]
    assert worker.is_done
    assert worker.cleanup_error is not None


@pytest.mark.asyncio
async def test_worker_task_is_created_through_the_loop_task_factory() -> None:
    # Worker creation must honor the event loop's task factory so applications
    # supervising or instrumenting tasks through set_task_factory can discover
    # the connection worker.
    loop = asyncio.get_running_loop()
    created: list[asyncio.Task[object]] = []

    def factory(
        loop_: asyncio.AbstractEventLoop, coro: Coroutine[Any, Any, object], **kwargs: object
    ) -> asyncio.Task[object]:
        task = asyncio.Task(coro, loop=loop_, **kwargs)  # type: ignore[arg-type]
        created.append(task)
        return task

    loop.set_task_factory(factory)
    try:
        server = TaskBoundServer()
        manager = MCPServerManager([server], connect_in_parallel=True)
        await asyncio.wait_for(manager.connect_all(), timeout=TEST_TIMEOUT_SECONDS)
        worker = manager._workers[server]
        assert worker._task in created
    finally:
        loop.set_task_factory(None)
