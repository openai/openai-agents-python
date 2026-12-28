"""Import a pinned document from the OpenAI Skills API."""

from __future__ import annotations

import hashlib
import json
import re
from contextlib import AbstractAsyncContextManager, nullcontext

from openai import AsyncOpenAI

from .._package_sources.archive import read_bounded
from ..exceptions import UserError
from ..models import _openai_shared
from .skill import Skill


def skill_client(client: AsyncOpenAI | None) -> AbstractAsyncContextManager[AsyncOpenAI]:
    """Borrow a configured client or own a temporary client for one import."""
    if client is None:
        client = _openai_shared.get_default_openai_client()
    if client is not None:
        return nullcontext(client)
    return AsyncOpenAI(api_key=_openai_shared.get_default_openai_key())


async def import_skill(
    client: AsyncOpenAI,
    skill_id: str,
    *,
    version: str = "default",
    source: str = "standalone",
    resources: bool = False,
) -> Skill:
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

    try:
        skill = await package(version)
        if (skill.name, skill.description) == (metadata.name, metadata.description):
            return skill
    except Exception:
        # Raise outside the handler to keep private response data out of UserError.__context__.
        pass
    raise UserError("Pinned skill content unavailable.")
