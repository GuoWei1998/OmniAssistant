"""Trusted host MCP configuration. Credentials never enter RunConfig or model input."""

import json
import math
import re
from collections.abc import Callable
from dataclasses import dataclass, field

import httpx


@dataclass(frozen=True)
class ServerConfig:
    name: str
    url: str
    tools: tuple[str, ...]
    read_only: tuple[str, ...] = ()
    token: str = field(default="", repr=False)
    timeout_s: float = 15

    def __post_init__(self):
        try:
            url = httpx.URL(self.url)
            valid_url = (
                url.scheme in ("http", "https")
                and url.host
                and not url.userinfo
                and not url.query
                and not url.fragment
            )
        except (ValueError, TypeError, httpx.InvalidURL):
            valid_url = False
        if (
            not re.fullmatch(r"[a-z][a-z0-9_-]{0,23}", self.name)
            or not valid_url
            or type(self.tools) is not tuple
            or not 1 <= len(self.tools) <= 32
            or len(set(self.tools)) != len(self.tools)
            or any(not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name) for name in self.tools)
            or any(len(f"mcp__{self.name}__{name}") > 64 for name in self.tools)
            or type(self.read_only) is not tuple
            or len(set(self.read_only)) != len(self.read_only)
            or not set(self.read_only) <= set(self.tools)
            or type(self.timeout_s) not in (float, int)
            or not math.isfinite(self.timeout_s)
            or not 0 < self.timeout_s <= 120
            or not isinstance(self.token, str)
            or len(self.token) > 4096
            or any(c in self.token for c in "\r\n")
        ):
            raise ValueError("Invalid MCP server configuration.")


def load_servers(raw: str, value: Callable[[str], str]) -> tuple[ServerConfig, ...]:
    try:
        if len(raw.encode()) > 64 * 1024:
            raise ValueError()
        entries = json.loads(raw)
        if not isinstance(entries, list) or len(entries) > 8:
            raise ValueError()
        servers = []
        for entry in entries:
            if not isinstance(entry, dict) or set(entry) - {
                "name",
                "url",
                "tools",
                "read_only",
                "token_env",
                "timeout_s",
            }:
                raise ValueError()
            token_env = entry.get("token_env")
            if token_env is not None and (
                not isinstance(token_env, str) or not re.fullmatch(r"[A-Z][A-Z0-9_]*", token_env)
            ):
                raise ValueError()
            token = value(token_env) if token_env else ""
            if token_env and not token:
                raise ValueError()
            if not isinstance(entry.get("tools"), list) or not isinstance(
                entry.get("read_only", []), list
            ):
                raise ValueError()
            servers.append(
                ServerConfig(
                    entry["name"],
                    entry["url"],
                    tuple(entry["tools"]),
                    tuple(entry.get("read_only", [])),
                    token,
                    entry.get("timeout_s", 15),
                )
            )
        if len({server.name for server in servers}) != len(servers):
            raise ValueError()
        return tuple(servers)
    except (ValueError, TypeError, KeyError):
        # JSON values may contain credentials; never echo arbitrary input or parser errors.
        raise ValueError("Invalid OMNIASSISTANT_MCP_SERVERS or missing MCP credential.") from None
