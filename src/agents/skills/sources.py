"""Distribution adapters for trusted packages."""

from __future__ import annotations

import re
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager, nullcontext
from dataclasses import dataclass, field
from typing import TYPE_CHECKING
from uuid import uuid4

from .._package_sources.archive import path_parts
from .._package_sources.git_source import github_readers, validate_github_repo, validate_sha
from ..exceptions import UserError
from . import _resources as skill_resources

if TYPE_CHECKING:
    import httpx2


__all__ = ["GitSource"]

_GITHUB_API = "https://api.github.com/"


@dataclass(frozen=True, repr=False, kw_only=True)
class GitSource:
    """Resolve a ref and fetch a ZIP rooted at the requested directory of that commit.

    Inject both operations for a private forge, CI mirror or approved local repository.
    Keep authentication and repository configuration in the application.
    """

    resolve: Callable[[str], Awaitable[str]]
    fetch: Callable[[str, str], Awaitable[bytes]]

    origin: str = field(default_factory=lambda: uuid4().hex)
    """Set a stable, repository-specific key to restore across custom adapter instances."""
    _fetch_resources: Callable[[str, str], Awaitable[bytes]] | None = None
    _open: Callable[[], AbstractAsyncContextManager[GitSource]] | None = None

    def _identity(self, subpath: str) -> str:
        return skill_resources.fingerprint("git", self.origin, subpath)

    async def archive(
        self, ref: str, *, subpath: str = "", resources: bool = False
    ) -> tuple[str, bytes]:
        if subpath:
            path_parts(subpath)
        try:
            connection = self._open() if self._open is not None else nullcontext(self)
            async with connection as source:
                sha = validate_sha(await source.resolve(ref))
                if re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", ref) and sha != ref.lower():
                    raise ValueError
                fetch = (
                    source._fetch_resources
                    if resources and source._fetch_resources is not None
                    else source.fetch
                )
                return sha, await fetch(sha, subpath)
        except Exception:
            pass
        raise UserError("Could not fetch the pinned Git package.")

    @classmethod
    def github(cls, repo: str, *, client: httpx2.AsyncClient | None = None) -> GitSource:
        """Read owner/repository from GitHub, resolving each import to a commit.

        The SDK opens and closes one anonymous client per import by default.

        Supply your own HTTPS client for authentication or GitHub Enterprise.
        Configure its API base URL and close it after use.
        """
        validate_github_repo(repo)
        if client is None:
            return cls._public_github(repo)
        resolve, fetch = github_readers(client, repo)
        _, package = github_readers(client, repo, resources=True)
        # Use the request path so the root URL has the same identity with or without a slash.
        base_url = client.base_url.copy_with(raw_path=client.base_url.raw_path)
        return cls(
            resolve=resolve,
            fetch=fetch,
            origin=skill_resources.fingerprint(str(base_url), repo),
            _fetch_resources=package,
        )

    @classmethod
    def _public_github(cls, repo: str) -> GitSource:
        @asynccontextmanager
        async def connect() -> AsyncIterator[GitSource]:
            import httpx2

            async with httpx2.AsyncClient(base_url=_GITHUB_API, timeout=30) as client:
                yield cls.github(repo, client=client)

        # Standalone callbacks also work outside the shared connection scope of archive().
        async def resolve(ref: str) -> str:
            async with connect() as source:
                return await source.resolve(ref)

        async def fetch(sha: str, subpath: str) -> bytes:
            async with connect() as source:
                return await source.fetch(sha, subpath)

        return cls(
            resolve=resolve,
            fetch=fetch,
            origin=skill_resources.fingerprint(_GITHUB_API, repo),
            _open=connect,
        )
