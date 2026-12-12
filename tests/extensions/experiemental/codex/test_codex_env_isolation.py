from __future__ import annotations

import asyncio
import importlib
import json
import os
import sys
from collections.abc import Iterator
from types import MappingProxyType
from typing import Any

import pytest

from agents.extensions.experimental.codex import CodexOptions, CodexToolResult, codex_tool
from agents.tool_context import ToolContext

module = importlib.import_module("agents.extensions.experimental.codex.codex_tool")

# A local JSONL child observes the real subprocess environment without using a CLI or provider.
# ScriptedModel cannot observe this process boundary; only the executable is substituted.
_CHILD = """
import json, os, sys
prompt = sys.stdin.read()
keys = [
    "CODEX_API_KEY", "OPENAI_API_KEY", "OPENAI_BASE_URL", "HTTPS_PROXY", "NO_PROXY",
    "CODEX_INTERNAL_ORIGINATOR_OVERRIDE", "SYNTHETIC_VALUE",
]
observed = {key: os.environ.get(key) for key in keys}
observed["prompt"] = prompt
observed["args"] = sys.argv[1:]
print(json.dumps({"type": "thread.started", "thread_id": "synthetic-thread"}))
print(json.dumps({"type": "item.completed", "item": {
    "id": "synthetic-item", "type": "agent_message", "text": json.dumps(observed),
}}))
print(json.dumps({"type": "turn.completed", "usage": {
    "input_tokens": 2, "cached_input_tokens": 0, "output_tokens": 3,
}}))
"""


@pytest.fixture
def subprocess_loop() -> Iterator[asyncio.AbstractEventLoop]:
    # Modal installs a selector policy on Windows, which cannot start subprocesses.
    loop: asyncio.AbstractEventLoop
    if sys.platform == "win32":
        loop = asyncio.ProactorEventLoop()
    else:
        loop = asyncio.new_event_loop()
    try:
        yield loop
    finally:
        loop.run_until_complete(loop.shutdown_asyncgens())
        loop.run_until_complete(loop.shutdown_default_executor())
        loop.close()


@pytest.fixture
def subprocess_env() -> dict[str, str]:
    return {}


@pytest.fixture
def local_child(monkeypatch: pytest.MonkeyPatch, subprocess_env: dict[str, str]) -> dict[str, Any]:
    monkeypatch.delenv("CODEX_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setenv("HTTPS_PROXY", "http://host-proxy.invalid:8080")
    monkeypatch.setenv("NO_PROXY", "host-only.invalid")
    monkeypatch.setenv("SYNTHETIC_VALUE", "host-value")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://host.invalid")
    monkeypatch.setenv("CODEX_INTERNAL_ORIGINATOR_OVERRIDE", "synthetic-host-originator")
    monkeypatch.setattr(module._openai_shared, "get_default_openai_key", lambda: "placeholder-sdk")
    real_launch = asyncio.create_subprocess_exec
    captured: dict[str, Any] = {}

    async def launch(executable: str, *args: str, **kwargs: Any) -> asyncio.subprocess.Process:
        captured["executable"] = executable
        captured["limit"] = kwargs["limit"]
        subprocess_env.update(kwargs["env"])
        if sys.platform == "win32":
            # The Python stand-in needs SystemRoot even when the SDK sends an empty override.
            kwargs["env"] = {"SystemRoot": os.environ["SystemRoot"], **kwargs["env"]}
        return await real_launch(sys.executable, "-c", _CHILD, *args, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
    return captured


async def invoke(options: CodexOptions | dict[str, Any]) -> dict[str, Any]:
    tool = codex_tool(codex_options=options, failure_error_function=None)
    arguments = json.dumps(
        {
            "inputs": [{"type": "text", "text": "synthetic prompt", "path": ""}],
            "thread_id": "selected-thread",
        }
    )
    context = ToolContext(
        context=None, tool_name=tool.name, tool_call_id="synthetic-call", tool_arguments=arguments
    )
    result = await tool.on_invoke_tool(context, arguments)
    assert isinstance(result, CodexToolResult)
    assert result.thread_id == "synthetic-thread"
    assert context.usage.total_tokens == 5
    observed: dict[str, Any] = json.loads(result.response)
    assert observed["prompt"] == "synthetic prompt"
    assert observed["args"][-4:] == ["resume", "--", "selected-thread", "-"]
    return observed


@pytest.mark.parametrize("as_mapping", [False, True], ids=["typed", "mapping"])
@pytest.mark.parametrize("host_source", ["codex", "openai", "sdk"])
@pytest.mark.parametrize("empty", [False, True], ids=["custom-env", "empty-env"])
def test_explicit_env_excludes_implicit_credentials(
    monkeypatch: pytest.MonkeyPatch,
    local_child: dict[str, Any],
    subprocess_loop: asyncio.AbstractEventLoop,
    subprocess_env: dict[str, str],
    as_mapping: bool,
    host_source: str,
    empty: bool,
) -> None:
    if host_source != "sdk":
        monkeypatch.setenv(
            "CODEX_API_KEY" if host_source == "codex" else "OPENAI_API_KEY", "placeholder-host"
        )
    env = {} if empty else {"SYNTHETIC_VALUE": "child-☃", "HTTPS_PROXY": "http://child.invalid"}
    original_env = dict(env)
    values: dict[str, Any] = {
        "env": MappingProxyType(env),
        "base_url": "https://gateway.invalid",
        "codex_path_override": "/synthetic/codex",
        "codex_subprocess_stream_limit_bytes": 131072,
    }
    options = values if as_mapping else CodexOptions(**values)
    observed = subprocess_loop.run_until_complete(invoke(options))
    assert observed["CODEX_API_KEY"] is None
    assert observed["OPENAI_API_KEY"] is None
    assert observed["OPENAI_BASE_URL"] == "https://gateway.invalid"
    assert observed["SYNTHETIC_VALUE"] == env.get("SYNTHETIC_VALUE")
    assert observed["HTTPS_PROXY"] == env.get("HTTPS_PROXY")
    assert observed["NO_PROXY"] is None
    assert observed["CODEX_INTERNAL_ORIGINATOR_OVERRIDE"] == "codex_sdk_ts"
    assert local_child == {"executable": "/synthetic/codex", "limit": 131072}
    assert subprocess_env == {
        **original_env,
        "OPENAI_BASE_URL": "https://gateway.invalid",
        "CODEX_INTERNAL_ORIGINATOR_OVERRIDE": "codex_sdk_ts",
    }
    assert env == original_env
    assert values["env"] == original_env


@pytest.mark.parametrize(
    ("env", "explicit_key", "expected_key"),
    [
        ({"OPENAI_API_KEY": "placeholder-child-openai"}, None, "placeholder-child-openai"),
        (
            {
                "CODEX_API_KEY": "placeholder-child-codex",
                "OPENAI_API_KEY": "placeholder-child-openai",
            },
            None,
            "placeholder-child-codex",
        ),
        (
            {"CODEX_API_KEY": "placeholder-child-codex"},
            "placeholder-explicit",
            "placeholder-explicit",
        ),
        ({}, "placeholder-explicit", "placeholder-explicit"),
        ({"CODEX_API_KEY": "", "OPENAI_API_KEY": ""}, None, ""),
    ],
    ids=["child-openai", "child-codex-first", "explicit-first", "migration", "blank-keys"],
)
def test_explicit_credentials_preserve_child_configuration(
    monkeypatch: pytest.MonkeyPatch,
    local_child: dict[str, Any],
    subprocess_loop: asyncio.AbstractEventLoop,
    subprocess_env: dict[str, str],
    env: dict[str, str],
    explicit_key: str | None,
    expected_key: str,
) -> None:
    monkeypatch.setenv("CODEX_API_KEY", "placeholder-host")
    child_env = {
        **env,
        "HTTPS_PROXY": "http://child-proxy.invalid:8080",
        "NO_PROXY": "child-only.invalid",
        "CODEX_INTERNAL_ORIGINATOR_OVERRIDE": "synthetic-originator",
    }
    original_env = dict(child_env)
    options = CodexOptions("/synthetic/codex", None, explicit_key, child_env)
    observed = subprocess_loop.run_until_complete(invoke(options))
    assert observed["CODEX_API_KEY"] == expected_key
    assert observed["OPENAI_API_KEY"] == child_env.get("OPENAI_API_KEY")
    assert observed["HTTPS_PROXY"] == child_env["HTTPS_PROXY"]
    assert observed["NO_PROXY"] == child_env["NO_PROXY"]
    assert observed["CODEX_INTERNAL_ORIGINATOR_OVERRIDE"] == "synthetic-originator"
    assert subprocess_env == {**original_env, "CODEX_API_KEY": expected_key}
    assert child_env == original_env


@pytest.mark.parametrize("omit_env", [False, True], ids=["none", "omitted"])
@pytest.mark.parametrize("source", ["codex", "openai", "sdk", "cli-default"])
def test_inherited_environment_preserves_auth_and_proxy_defaults(
    monkeypatch: pytest.MonkeyPatch,
    local_child: dict[str, Any],
    subprocess_loop: asyncio.AbstractEventLoop,
    subprocess_env: dict[str, str],
    omit_env: bool,
    source: str,
) -> None:
    if source == "codex":
        monkeypatch.setenv("CODEX_API_KEY", "placeholder-codex")
    if source in {"codex", "openai"}:
        monkeypatch.setenv("OPENAI_API_KEY", "placeholder-openai")
    if source == "cli-default":
        monkeypatch.setattr(module._openai_shared, "get_default_openai_key", lambda: None)
    values: dict[str, Any] = {"codex_path_override": "/synthetic/codex"}
    if not omit_env:
        values["env"] = None
    observed = subprocess_loop.run_until_complete(invoke(values))
    assert (
        observed["CODEX_API_KEY"]
        == {
            "codex": "placeholder-codex",
            "openai": "placeholder-openai",
            "sdk": "placeholder-sdk",
            "cli-default": None,
        }[source]
    )
    assert observed["HTTPS_PROXY"] == "http://host-proxy.invalid:8080"
    assert observed["NO_PROXY"] == "host-only.invalid"
    assert observed["SYNTHETIC_VALUE"] == "host-value"
    assert observed["OPENAI_BASE_URL"] == "https://host.invalid"
    assert observed["CODEX_INTERNAL_ORIGINATOR_OVERRIDE"] == "synthetic-host-originator"
    assert subprocess_env == {
        **os.environ,
        **({"CODEX_API_KEY": observed["CODEX_API_KEY"]} if observed["CODEX_API_KEY"] else {}),
    }
