"""Bind supported plugin declarations to explicitly supplied MCP clients."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from .plugin_manifest import SCHEMA, read_object

if TYPE_CHECKING:
    from ...mcp import MCPServerStreamableHttp


def _matches_endpoint(config: object, server: MCPServerStreamableHttp) -> bool:
    from ...mcp import MCPServerStreamableHttp

    if not isinstance(config, dict) or config.keys() - {"type", "url"}:
        return False
    url = config.get("url")
    if not (
        config.get("type") == "streamable-http"
        and isinstance(url, str)
        and isinstance(server, MCPServerStreamableHttp)
        and server.params["url"] == url
    ):
        return False
    try:
        endpoint = urlsplit(url)
        return (
            endpoint.scheme == "https"
            and bool(endpoint.hostname)
            and endpoint.username is None
            and "#" not in url
            and "${" not in url
        )
    except ValueError:
        return False


def bind_servers(
    path: Path | bytes, *, servers: Mapping[str, MCPServerStreamableHttp], skipped: list[str]
) -> tuple[MCPServerStreamableHttp, ...]:
    try:
        if isinstance(path, Path):
            path.lstat()
    except FileNotFoundError:
        return ()
    except OSError:
        skipped.append("Unreadable mcp.json.")
        return ()
    data = read_object(path)
    if not (
        data
        and data.keys() == {"$schema", "mcpServers"}
        and data["$schema"] == SCHEMA + "mcp.schema.json"
        and isinstance(data["mcpServers"], dict)
    ):
        skipped.append("Invalid mcp.json.")
        return ()
    bound = []
    for key, config in data["mcpServers"].items():
        client = servers.get(key)
        if client is not None and _matches_endpoint(config, client):
            bound.append(client)
        else:
            skipped.append(f"Unsupported or unbound MCP server: {key}")
    return tuple(bound)
