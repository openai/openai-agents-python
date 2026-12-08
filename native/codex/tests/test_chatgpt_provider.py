"""Fail-closed subscription login coverage; no real accounts or auth requests."""

import asyncio

import pytest

from openai_agents.codex import Agent, ChatGPTProvider, ResponsesProvider, RunError, RunHooks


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


@pytest.mark.parametrize("secret_storage", [True, False])
def test_local_subscription_session_opens_without_an_api_key(
    mock_model, monkeypatch, tmp_path, secret_storage
):
    import base64
    import json
    from datetime import datetime, timezone

    # The scripted server isolates the home directory and blocks outbound traffic.
    for key in ("OPENAI_BASE_URL", "CODEX_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.delenv(key)
    home = tmp_path / "login"
    home.mkdir()
    (home / "config.toml").write_text(
        'cli_auth_credentials_store = "file"\n'
        f"[features]\nsecret_auth_storage = {str(secret_storage).lower()}\n"
    )
    now = datetime.now(timezone.utc)

    def synthetic_token(data):
        payload = base64.urlsafe_b64encode(json.dumps(data).encode()).decode().rstrip("=")
        return f"fixture.{payload}.synthetic"

    credentials = {
        "auth_mode": "chatgpt",
        "last_refresh": now.isoformat(),
        "tokens": {
            "id_token": synthetic_token(
                {"https://api.openai.com/auth": {"chatgpt_account_id": "fixture-account"}}
            ),
            "access_token": synthetic_token({"exp": int(now.timestamp()) + 3600}),
            "refresh_token": "synthetic-refresh",
            "account_id": "fixture-account",
        },
    }
    (home / "auth.json").write_text(json.dumps(credentials))

    async def open_session():
        agent = Agent(model="test", provider=ChatGPTProvider())
        async with agent.session(codex_home=home) as session:
            assert session.id

    asyncio.run(asyncio.wait_for(open_session(), timeout=15))
    assert not mock_model.requests


def test_saved_api_key_cannot_satisfy_chatgpt_login(mock_model, monkeypatch, tmp_path):
    monkeypatch.delenv("OPENAI_BASE_URL")
    (tmp_path / "config.toml").write_text('cli_auth_credentials_store = "file"\n')
    (tmp_path / "auth.json").write_text('{"auth_mode":"apikey","OPENAI_API_KEY":"synthetic"}')
    with pytest.raises(RunError, match="local ChatGPT login"):
        asyncio.run(
            Agent(model="test", provider=ChatGPTProvider()).run("Hello", codex_home=tmp_path)
        )
    assert not mock_model.requests


def test_cli_home_cannot_redirect_subscription_traffic(mock_model, monkeypatch, tmp_path):
    monkeypatch.delenv("OPENAI_BASE_URL")
    (tmp_path / "config.toml").write_text('chatgpt_base_url = "https://example.invalid/"\n')
    with pytest.raises(RunError, match="built-in OpenAI endpoints"):
        asyncio.run(
            Agent(model="test").run("Hello", provider=ChatGPTProvider(), codex_home=tmp_path)
        )
    assert not mock_model.requests
