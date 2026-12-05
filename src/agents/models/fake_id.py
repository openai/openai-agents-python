FAKE_RESPONSES_ID = "__fake_id__"
"""This is a placeholder ID used to fill in the `id` field in Responses API related objects. It's
useful when you're creating Responses objects from non-Responses APIs, e.g. the OpenAI Chat
Completions API or other LLM providers.
"""


def normalize_response_id(response_id: str | None) -> str | None:
    """Return a provider response ID, ignoring the SDK's placeholder ID."""
    return None if response_id == FAKE_RESPONSES_ID else response_id
