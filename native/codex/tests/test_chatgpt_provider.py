"""Fail-closed subscription login coverage; no real accounts or auth requests."""

import asyncio
import base64
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from openai_agents.codex import (
    Agent,
    ChatGPTProvider,
    InMemorySessionStorage,
    ResponsesProvider,
    RunError,
    RunHooks,
    Session,
    codex_version,
)


def test_chatgpt_provider_is_explicit_and_has_no_credentials():
    provider = ChatGPTProvider()
    assert repr(provider) == "ChatGPTProvider()"
    assert vars(provider) == {}
    assert Agent(model="test").provider is None
    with pytest.raises(TypeError):
        ChatGPTProvider(api_key="synthetic-key")


def test_missing_chatgpt_login_never_falls_back_to_api_key(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.delenv("CODEX_API_KEY", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-api-key-not-for-chatgpt")
    home = tmp_path / "codex"
    home.mkdir()
    (home / "config.toml").write_text('cli_auth_credentials_store = "file"\n')
    with pytest.raises(RunError, match="local ChatGPT login"):
        asyncio.run(Agent(model="test").run("Hello", provider=ChatGPTProvider(), codex_home=home))
    assert not (home / "auth.json").exists()


@pytest.mark.parametrize(
    "name",
    ["OPENAI_BASE_URL", "CODEX_REFRESH_TOKEN_URL_OVERRIDE", "CODEX_APP_SERVER_LOGIN_CLIENT_ID"],
)
def test_chatgpt_rejects_endpoint_overrides_before_login(tmp_path, monkeypatch, name):
    monkeypatch.setenv(name, "https://example.invalid")
    with pytest.raises(RunError, match="endpoint or login overrides"):
        asyncio.run(
            Agent(model="test").run("Hello", provider=ChatGPTProvider(), codex_home=tmp_path)
        )
    assert not (tmp_path / "auth.json").exists()


def test_chatgpt_rejects_configured_provider_before_login(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    (tmp_path / "config.toml").write_text('model_provider = "custom"\n')
    with pytest.raises(RunError, match="built-in OpenAI provider"):
        asyncio.run(
            Agent(model="test").run("Hello", provider=ChatGPTProvider(), codex_home=tmp_path)
        )


def test_chatgpt_model_hooks_never_open_a_relay(tmp_path):
    class Hooks(RunHooks):
        async def on_model_request(self, _context, _agent, _request):
            pytest.fail("No model request may reach a hook")

    with pytest.raises(ValueError, match="does not support"):
        asyncio.run(
            Agent(model="test").run(
                "Hello", provider=ChatGPTProvider(), hooks=Hooks(), codex_home=tmp_path
            )
        )


def test_chatgpt_rejects_mixed_handoff_providers(tmp_path):
    specialist = Agent(
        model="test", provider=ResponsesProvider(base_url="https://example.invalid", api_key="fake")
    )
    agent = Agent(model="test", handoffs=[specialist])
    with pytest.raises(ValueError, match="cannot be combined"):
        asyncio.run(agent.run("Hello", provider=ChatGPTProvider(), codex_home=tmp_path))


def test_agent_login_cannot_fall_back_to_an_implicit_key_at_handoff(mock_model):
    receiver = Agent(name="Receiver", model="test")
    agent = Agent(model="test", provider=ChatGPTProvider(), handoffs=[receiver])
    with pytest.raises(ValueError, match="cannot be combined"):
        asyncio.run(agent.run("Hello"))
    assert not mock_model.requests


def _chatgpt_login():
    now = datetime.now(timezone.utc)

    def synthetic_token(data):
        payload = base64.urlsafe_b64encode(json.dumps(data).encode()).decode().rstrip("=")
        return f"fixture.{payload}.synthetic"

    return {
        "auth_mode": "chatgpt",
        "last_refresh": now.isoformat(),
        "tokens": {
            "id_token": synthetic_token(
                {
                    "https://api.openai.com/auth": {
                        "chatgpt_account_id": "fixture-account",
                        "chatgpt_user_id": "fixture-user",
                    }
                }
            ),
            "access_token": synthetic_token({"exp": int(now.timestamp()) + 3600}),
            "refresh_token": "synthetic-refresh",
            "account_id": "fixture-account",
        },
    }


def test_packaged_login_status_and_version(tmp_path, mock_model):
    home = tmp_path / "login"
    home.mkdir()
    (home / "config.toml").write_text(
        'cli_auth_credentials_store = "file"\n[features]\nsecret_auth_storage = false\n'
    )
    (tmp_path / "codex_cli_bin.py").write_text("raise SystemExit(73)\n")
    env = {**os.environ, "CODEX_HOME": str(home), "PATH": "", "PYTHONPATH": str(tmp_path)}

    def cli(*args, isolated=True):
        flags = ["-I"] if isolated else []
        return subprocess.run(
            [sys.executable, *flags, "-m", "openai_agents.codex", *args],
            cwd=tmp_path,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=20,
        )

    version = cli()
    assert version.returncode == 0
    assert version.stdout.strip() == codex_version()
    help_text = cli("login", "--help")
    assert help_text.returncode == 0
    assert "--device-auth" in help_text.stdout
    assert "status" in help_text.stdout

    unsafe = cli("login", "status", isolated=False)
    assert unsafe.returncode == 2
    assert "python -I -m openai_agents.codex login" in unsafe.stderr

    before = cli("login", "status")
    assert before.returncode == 1
    assert "Not logged in" in before.stderr

    (home / "auth.json").write_text('{"auth_mode":"apikey","OPENAI_API_KEY":"synthetic-key"}')
    api_key = cli("login", "status")
    assert api_key.returncode == 0
    assert "API key configured" in api_key.stderr
    assert "synthetic-key" not in api_key.stderr

    login = _chatgpt_login()
    (home / "auth.json").write_text(json.dumps(login))
    after = cli("login", "status")
    assert after.returncode == 0
    assert "Logged in using ChatGPT" in after.stderr
    for value in [*login["tokens"].values(), "fixture-user"]:
        assert value not in after.stdout + after.stderr
    assert not mock_model.requests


@pytest.mark.parametrize("args", [[], ["--device-auth"]], ids=["browser", "device"])
def test_packaged_login_uses_bundled_cli(monkeypatch, tmp_path, args):
    from openai_agents.codex import __main__

    # Let a stand-in CLI record the arguments without starting a real sign-in.
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("codex_cli_bin.bundled_codex_path", lambda: sys.executable)
    isolated = SimpleNamespace(
        argv=["openai_agents.codex", "login", *args], flags=SimpleNamespace(isolated=1)
    )
    monkeypatch.setattr(__main__, "sys", isolated)
    (tmp_path / "login").write_text(
        "import json, sys\n"
        "from pathlib import Path\n"
        "Path('args.json').write_text(json.dumps(sys.argv[1:]))\n"
        "sys.exit(7)\n"
    )
    assert __main__.main() == 7
    assert json.loads((tmp_path / "args.json").read_text()) == args


@pytest.mark.parametrize(
    "args",
    [
        ["exec"],
        ["login", "--with-api-key"],
        ["login", "--with-access-token"],
        ["login", "--config", "model_provider=custom"],
        ["login", "status", "--device-auth"],
    ],
)
def test_packaged_login_rejects_other_commands_and_auth_modes(monkeypatch, args):
    from openai_agents.codex import __main__

    monkeypatch.setattr(
        "codex_cli_bin.bundled_codex_path", lambda: pytest.fail("Unexpected launch")
    )
    monkeypatch.setattr(sys, "argv", ["openai_agents.codex", *args])
    with pytest.raises(SystemExit) as exc:
        __main__.main()
    assert exc.value.code == 2


@pytest.mark.parametrize("secret_storage", [True, False])
def test_local_subscription_session_opens_without_an_api_key(
    mock_model, monkeypatch, tmp_path, secret_storage
):
    # The scripted server isolates the home directory and blocks outbound traffic.
    for key in ("OPENAI_BASE_URL", "CODEX_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.delenv(key)
    home = tmp_path / "login"
    home.mkdir()
    (home / "config.toml").write_text(
        'cli_auth_credentials_store = "file"\n'
        f"[features]\nsecret_auth_storage = {str(secret_storage).lower()}\n"
    )
    credentials = _chatgpt_login()
    (home / "auth.json").write_text(json.dumps(credentials))

    async def open_session():
        agent = Agent(model="test", provider=ChatGPTProvider())
        storage = InMemorySessionStorage()
        async with agent.session(codex_home=home, storage=storage) as session:
            session_id = session.id
            assert session_id
        async with storage.lock(session_id) as saved:
            snapshot = saved.state.to_json()
            for value in [*credentials["tokens"].values(), "fixture-user"]:
                assert value not in snapshot
        async with Session.resume(
            session_id, storage=storage, provider=ChatGPTProvider(), codex_home=home
        ) as resumed:
            assert resumed.id == session_id

    asyncio.run(asyncio.wait_for(open_session(), timeout=15))
    assert not mock_model.requests


@pytest.mark.parametrize("stream", [False, True], ids=["run", "stream"])
@pytest.mark.parametrize("resume", [False, True], ids=["new", "resume"])
@pytest.mark.parametrize("invalid_login", ["missing", "apikey", "missing_tokens", "blank_token"])
def test_chatgpt_requires_credentials_before_dispatch(
    mock_model, monkeypatch, tmp_path, stream, resume, invalid_login
):
    monkeypatch.delenv("OPENAI_BASE_URL")
    # Use only the file so removing it also removes the active login.
    (tmp_path / "config.toml").write_text(
        'cli_auth_credentials_store = "file"\n[features]\nsecret_auth_storage = false\n'
    )
    login = tmp_path / "auth.json"
    agent = Agent(model="test", provider=ChatGPTProvider())
    storage = InMemorySessionStorage()

    async def run():
        session_id = None
        if resume:
            login.write_text(json.dumps(_chatgpt_login()))
            async with agent.session(codex_home=tmp_path, storage=storage) as session:
                session_id = session.id
                previous = session.snapshot()

        if invalid_login == "missing":
            login.unlink(missing_ok=True)
        elif invalid_login == "apikey":
            login.write_text('{"auth_mode":"apikey","OPENAI_API_KEY":"synthetic"}')
        elif invalid_login == "missing_tokens":
            login.write_text('{"auth_mode":"chatgpt"}')
        else:
            credentials = _chatgpt_login()
            credentials["tokens"]["access_token"] = "  "
            login.write_text(json.dumps(credentials))

        options = {"storage": storage, "session_id": session_id, "codex_home": tmp_path}
        with pytest.raises(RunError, match="local ChatGPT login") as exc:
            if stream:
                async for _ in agent.stream("Hello", **options):
                    pytest.fail("No turn should start without credentials")
            else:
                await agent.run("Hello", **options)
        assert exc.value.code == "unauthorized"
        assert "python -I -m openai_agents.codex login" in str(exc.value)
        if resume:
            async with storage.lock(session_id) as saved:
                assert saved.state == previous

    asyncio.run(asyncio.wait_for(run(), timeout=15))
    assert not mock_model.requests


def test_cli_home_cannot_redirect_subscription_traffic(mock_model, monkeypatch, tmp_path):
    monkeypatch.delenv("OPENAI_BASE_URL")
    (tmp_path / "config.toml").write_text('chatgpt_base_url = "https://example.invalid/"\n')
    with pytest.raises(RunError, match="built-in OpenAI endpoints"):
        asyncio.run(
            Agent(model="test").run("Hello", provider=ChatGPTProvider(), codex_home=tmp_path)
        )
    assert not mock_model.requests
