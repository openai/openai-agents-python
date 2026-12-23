"""Explicit, application-owned distribution adapters for trusted packages."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Awaitable, Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING
from uuid import uuid4

from ..exceptions import UserError
from .internal import skill_loading, skill_resources
from .internal.archive import path_parts
from .internal.git_source import github_readers, validate_sha
from .skill import Skill

if TYPE_CHECKING:
    import httpx2

    from ..experimental.components import ScriptRuntime

__all__ = ["GitSource", "SkillStore"]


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

    def _identity(self, subpath: str) -> str:
        return skill_resources.fingerprint("git", self.origin, subpath)

    async def archive(
        self, ref: str, *, subpath: str = "", resources: bool = False
    ) -> tuple[str, bytes]:
        if subpath:
            path_parts(subpath)
        try:
            sha = validate_sha(await self.resolve(ref))
            if re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", ref) and sha != ref.lower():
                raise ValueError
            fetch = (
                self._fetch_resources
                if resources and self._fetch_resources is not None
                else self.fetch
            )
            return sha, await fetch(sha, subpath)
        except Exception:
            pass
        raise UserError("Could not fetch the pinned Git package.")

    @classmethod
    def github(cls, client: httpx2.AsyncClient, repo: str) -> GitSource:
        """Use a dedicated authenticated REST client with an HTTPS base URL, including GHES."""
        resolve, fetch = github_readers(client, repo)
        _, package = github_readers(client, repo, resources=True)
        return cls(
            resolve=resolve,
            fetch=fetch,
            origin=skill_resources.fingerprint(str(client.base_url), repo),
            _fetch_resources=package,
        )


class SkillStore:
    """An application-owned, single-event-loop cache for one tenant and principal.

    Give each grant its own store. The synchronous authorization predicate receives
    the application origin and immutable revision and must check current entitlement.
    """

    def __init__(self, *, tenant: str, principal: str, authorize: Callable[[str, str], bool]):
        if not tenant or not principal:
            raise UserError("A skill store requires a tenant and principal.")
        self._scope = (tenant, principal)
        self._authorize = authorize
        self._entries: dict[str, skill_loading.Entry] = {}

    @contextmanager
    def activate(self) -> Iterator[None]:
        """Activate the store for the entire run or Realtime session, including resume."""
        with skill_loading.activate(self):
            yield

    def _check(self, origin: str, *, revision: str) -> None:
        try:
            if self._authorize(origin, revision) is True:
                return
        except Exception:
            pass
        raise UserError("Skill access denied.")

    def defer(
        self,
        *,
        name: str,
        description: str,
        origin: str,
        revision: str,
        fetch: Callable[[str], Awaitable[str]],
        source: str = "standalone",
        expected_sha256: str | None = None,
        resources: Mapping[str, bytes] | None = None,
        allow_resources: bool | None = None,
        allow_scripts: bool | None = None,
        script_runtime: ScriptRuntime | None = None,
    ) -> Skill:
        """Register metadata and a pinned UTF-8 Markdown reader, without fetching a body."""
        policy = skill_resources.SkillPolicy(
            allow_resources=allow_resources,
            allow_scripts=allow_scripts,
            script_runtime=script_runtime,
        )
        if not origin or not revision:
            raise UserError("A deferred skill requires a stable origin and revision.")
        self._check(origin, revision=revision)
        key = hashlib.sha256(
            json.dumps(
                [self._scope, origin, revision, name, description, source, expected_sha256]
            ).encode()
        ).hexdigest()
        skill = Skill(
            name,
            description=description,
            markdown="",
            source=source,
            revision=revision,
            _binding=key,
            _files=skill_resources.snapshot(resources or {}),
            _expected=expected_sha256,
            _policy=policy,
        )
        if key in self._entries:
            # Refresh the client for future reads without discarding a pinned result or task.
            self._entries[key].fetch = fetch
        else:
            self._entries[key] = skill_loading.Entry(origin=origin, revision=revision, fetch=fetch)
        return skill
