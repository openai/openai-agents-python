"""Resolve Git references and fetch pinned repository trees."""

from __future__ import annotations

import base64
import io
import json
import re
import zipfile
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from .._package_sources.archive import MAX_BYTES, MAX_FILES, path_parts, read_bounded
from ..exceptions import UserError

if TYPE_CHECKING:
    import httpx2


def validate_sha(value: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", value):
        raise ValueError
    return value


def validate_github_repo(repo: str) -> None:
    if len(path_parts(repo)) != 2 or not re.fullmatch(r"[\w.-]+/[\w.-]+", repo):
        raise UserError("Provide an owner/repository name.")


def github_readers(
    client: httpx2.AsyncClient, repo: str, *, resources: bool = False
) -> tuple[Callable[[str], Awaitable[str]], Callable[[str, str], Awaitable[bytes]]]:
    if client.base_url.scheme != "https" or not client.base_url.host:
        raise UserError("Provide a GitHub API client with an HTTPS base URL.")

    base_url = client.base_url

    async def get(endpoint: str, *, params: dict[str, str] | None = None) -> dict[str, Any]:
        if client.base_url != base_url:
            raise ValueError
        async with client.stream(
            "GET", f"repos/{repo}/{endpoint}", params=params, follow_redirects=False
        ) as response:
            response.raise_for_status()
            value = json.loads(await read_bounded(response.aiter_bytes()))
            if client.base_url != base_url or not isinstance(value, dict):
                raise ValueError
            return value

    async def resolve(ref: str) -> str:
        if not ref or ref in (".", ".."):
            raise ValueError
        result = await get("commits/" + quote(ref, safe=""))
        return validate_sha(result["sha"])

    async def fetch(sha: str, subpath: str) -> bytes:
        commit = await get("git/commits/" + validate_sha(sha))
        if commit["sha"] != sha:
            raise ValueError
        tree = validate_sha(commit["tree"]["sha"])

        # Descend by object ID so unrelated monorepo files never need downloading.
        async def entries(oid: str, *, recursive: bool = False) -> list[dict[str, Any]]:
            result = await get("git/trees/" + oid, params={"recursive": "1"} if recursive else None)
            if result["sha"] != oid or result["truncated"] is not False:
                raise ValueError
            items: list[dict[str, Any]] = result["tree"]
            return items

        if subpath:
            for segment in path_parts(subpath):
                (child,) = [
                    row
                    for row in await entries(tree)
                    if row["path"] == segment and row["type"] == "tree"
                ]
                tree = validate_sha(child["sha"])
        rows = await entries(tree, recursive=True)
        if len(rows) > MAX_FILES:
            raise ValueError
        output = io.BytesIO()
        with zipfile.ZipFile(output, "w") as archive:
            # Keep package declarations even when we omit their unrelated blobs.
            directories: set[str] = set()
            for row in rows:
                name = row["path"]
                parts = path_parts(name)
                if row["type"] == "tree":
                    directories.add(name)
                    continue
                if row["type"] != "blob" or row["mode"] not in ("100644", "100755"):
                    raise ValueError
                include_file = resources and re.fullmatch(
                    r"(?:skills/[^/]+/)?(?:references|assets|scripts)/.+", name
                )
                if not include_file and not re.fullmatch(
                    r"(skills|SKILL\.md|plugin\.json|mcp\.json|hooks\.json|skills/[^/]+/SKILL\.md)",
                    name,
                ):
                    # Keep implied directories in sparse indexes and invalid skill entries.
                    if parts[0] == "skills":
                        directories.add("/".join(parts[:2]))
                    elif parts[0] in ("hooks.json", "mcp.json"):
                        directories.add(parts[0])
                    continue
                oid = validate_sha(row["sha"])
                blob = await get("git/blobs/" + oid)
                if blob["sha"] != oid or blob["encoding"] != "base64":
                    raise ValueError
                content = base64.b64decode(blob["content"].replace("\n", ""), validate=True)
                if output.tell() + len(content) > MAX_BYTES:
                    raise ValueError
                archive.writestr(name, content)
            for directory in sorted(directories):
                archive.writestr(directory + "/", b"")
        return output.getvalue()

    return resolve, fetch
