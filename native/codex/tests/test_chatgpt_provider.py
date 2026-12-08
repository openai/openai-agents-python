"""Fail-closed subscription login coverage; no real accounts or auth requests."""

import asyncio
import base64
import json
from datetime import datetime, timezone

import pytest

from openai_agents.codex import (
    Agent,
    ChatGPTProvider,
    InMemorySessionStorage,
    ResponsesProvider,
    RunError,
    RunHooks,
    Session,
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
