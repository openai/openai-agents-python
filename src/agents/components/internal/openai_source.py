"""Import a pinned document using an application-owned OpenAI client."""

from __future__ import annotations

import hashlib
import json
import re
from typing import TYPE_CHECKING

from ...exceptions import UserError
from ..skill import Skill
from .archive import read_bounded

if TYPE_CHECKING:
    from openai import AsyncOpenAI

    from ..sources import SkillStore


async def import_skill(
    client: AsyncOpenAI,
    skill_id: str,
    *,
    version: str = "default",
    source: str = "standalone",
    store: SkillStore | None = None,
    resources: bool = False,
) -> Skill:
    if store is not None and resources:
        raise UserError(
            "Import OpenAI resources eagerly or supply pinned files to SkillStore.defer."
        )

    # Scope IDs to the configured API and account without retaining credentials on the agent.
    def account() -> tuple[str, str | None, str | None]:
        return str(client.base_url), client.organization, client.project

    pinned_account = account()
    namespace = hashlib.sha256(json.dumps(pinned_account).encode()).hexdigest()
    origin = f"openai:{namespace}:{skill_id}"
    try:
        if version in ("default", "latest"):
            root = await client.skills.retrieve(skill_id)
            if account() != pinned_account or root.id != skill_id:
                raise ValueError
            version = root.default_version if version == "default" else root.latest_version
        if not re.fullmatch(r"[0-9]+", version):
            raise ValueError
        metadata = await client.skills.versions.retrieve(version, skill_id=skill_id)
        if (
            account() != pinned_account
            or metadata.skill_id != skill_id
            or metadata.version != version
        ):
            raise ValueError
    except Exception:
        metadata = None
    if metadata is None:
        raise UserError("Could not resolve the requested skill version.")

    async def package(pinned: str) -> Skill:
        if account() != pinned_account:
            raise ValueError
        async with client.skills.versions.content.with_streaming_response.retrieve(
            pinned, skill_id=skill_id
        ) as response:
            data = await read_bounded(response.iter_bytes())
        if account() != pinned_account:
            raise ValueError
        return Skill.from_zip(
            data, source=source, revision=pinned, origin=origin, allow_resources=resources
        )

    async def fetch(pinned: str) -> str:
        return (await package(pinned)).markdown

    if store is not None:
        return store.defer(
            name=metadata.name,
            description=metadata.description,
            origin=origin,
            revision=version,
            fetch=fetch,
            source=source,
        )
    try:
        skill = await package(version)
        if (skill.name, skill.description) == (metadata.name, metadata.description):
            return skill
    except Exception:
        pass
    raise UserError("Pinned skill content unavailable.")
