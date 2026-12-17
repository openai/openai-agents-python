"""Local demo configuration shared by the client examples."""

from agents.extensions.a2a import A2AClient

BASE_URL = "http://127.0.0.1:8754"


def warehouse() -> A2AClient:
    return A2AClient(
        rpc_url=f"{BASE_URL}/rpc",
        card_url=f"{BASE_URL}/.well-known/agent-card.json",
    )
