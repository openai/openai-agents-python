"""Trusted model connection settings for one live session."""

from dataclasses import dataclass, field
from ipaddress import ip_address
from urllib.parse import urlsplit


@dataclass(frozen=True, kw_only=True)
class ModelProvider:
    """A Responses-compatible endpoint and credential for one live session.

    Requests ignore OPENAI_ORGANIZATION and OPENAI_PROJECT from the process.
    Supply fresh settings when restoring a session. HTTPS is required except
    for loopback HTTP endpoints. URLs cannot contain user information, a query,
    or a fragment. Endpoints and keys are not saved in conversation state.
    """

    base_url: str = field(repr=False)
    api_key: str = field(repr=False)

    def __post_init__(self) -> None:
        valid = False
        try:
            url = urlsplit(self.base_url)
            host = url.hostname
            loopback = host == "localhost"
            if host is not None and not loopback:
                try:
                    loopback = ip_address(host).is_loopback
                except ValueError:
                    pass
            valid = bool(
                host
                and (url.scheme == "https" or (url.scheme == "http" and loopback))
                and url.username is None
                and url.password is None
                and "?" not in self.base_url
                and "#" not in self.base_url
                and "\\" not in self.base_url
                and not any(
                    char.isspace() or ord(char) < 32 or ord(char) == 127 for char in self.base_url
                )
                and url.port != 0
            )
        except (TypeError, ValueError, AttributeError):
            valid = False
        if not valid:
            raise ValueError(
                "Provider base_url requires HTTPS (or loopback HTTP), "
                "without credentials, query or fragment"
            )
        if (
            not isinstance(self.api_key, str)
            or not self.api_key.strip()
            or any(char in self.api_key for char in "\r\n")
        ):
            raise ValueError("Provider api_key must be a nonempty single-line string")


def _provider(value: ModelProvider | None) -> ModelProvider | None:
    if value is None or isinstance(value, ModelProvider):
        return value
    raise TypeError("provider requires ModelProvider")
