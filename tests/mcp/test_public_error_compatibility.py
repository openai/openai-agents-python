from __future__ import annotations

import sys

import httpx
import pytest

from agents import UserError
from agents.mcp import MCPServerStreamableHttp

if sys.version_info < (3, 11):
    from exceptiongroup import BaseExceptionGroup


@pytest.mark.asyncio
# MCP v1 exposes the custom factory through its deprecated transport helper.
@pytest.mark.filterwarnings("ignore:^Use `streamable_http_client` instead[.]$:DeprecationWarning")
@pytest.mark.parametrize("kind", ["status", "request", "mixed"])
async def test_public_client_factory_failures_preserve_released_details(kind: str) -> None:
    # The custom factory has been isolating ordinary HTTPX setup failures without network I/O.
    requests: list[httpx.Request] = []
    failures: list[Exception] = []

    def peer(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if kind == "status":
            return httpx.Response(429, headers={"Retry-After": "7"}, request=request)
        failure = httpx.ReadError("ordinary read interruption", request=request)
        failures.append(failure)
        if kind == "mixed":
            other = ValueError("ordinary peer validation failure")
            failures.append(other)
            raise BaseExceptionGroup("ordinary mixed failure", [failure, other])
        raise failure

    def factory(
        headers: dict[str, str] | None = None,
        timeout: httpx.Timeout | None = None,
        auth: httpx.Auth | None = None,
    ) -> httpx.AsyncClient:
        with httpx.Client(headers=headers, transport=httpx.MockTransport(peer)) as preflight:
            preflight.post("https://example.test/mcp").raise_for_status()
        return httpx.AsyncClient(headers=headers, timeout=timeout, auth=auth)

    server = MCPServerStreamableHttp(
        params={
            "url": "https://example.test/mcp",
            "headers": {"X-Caller-Id": "fixture"},
            "httpx_client_factory": factory,
        },
        max_retry_attempts=0,
    )
    with pytest.raises((UserError, httpx.ReadError, BaseExceptionGroup)) as caught:
        await server.connect()

    assert server.session is None
    if kind == "status":
        assert isinstance(caught.value, UserError)
        cause = caught.value.__cause__
        assert isinstance(cause, httpx.HTTPStatusError)
        assert cause.response.status_code == 429
        assert cause.response.headers["Retry-After"] == "7"
        assert cause.request is requests[0]
        assert cause.request.headers["X-Caller-Id"] == "fixture"
    elif kind == "request":
        assert isinstance(caught.value, httpx.ReadError)
        assert caught.value is failures[0]
        assert caught.value.request is requests[0]
        assert str(caught.value) == "ordinary read interruption"
    else:
        assert isinstance(caught.value, BaseExceptionGroup)
        read_group = caught.value.subgroup(httpx.ReadError)
        value_group = caught.value.subgroup(ValueError)
        assert read_group is not None and read_group.exceptions == (failures[0],)
        assert value_group is not None and value_group.exceptions == (failures[1],)
