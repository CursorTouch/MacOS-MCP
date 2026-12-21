"""Configuration loading and merge utilities for macos-mcp."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class ServerConfig:
    transport: str = "stdio"
    host: str = "localhost"
    port: int = 8000
    allow_insecure_remote: bool = False
    auth_key: str | None = None
    ssl_certfile: str | None = None
    ssl_keyfile: str | None = None


@dataclass
class SecurityConfig:
    ip_allowlist: list[str] = field(default_factory=list)
    oauth_client_id: str | None = None
    oauth_client_secret: str | None = None


@dataclass
class ToolsConfig:
    exclude: list[str] = field(default_factory=list)
    # Allowlist: when set, only these tools are registered. None = all tools.
    enabled: list[str] | None = None


def parse_enabled_tools(raw: str | None) -> list[str] | None:
    """Parse a comma-separated tool allowlist (MACOS_MCP_ENABLED_TOOLS).

    Returns None when unset, so behaviour is unchanged. Raises ValueError
    for a set-but-empty value, which would otherwise silently register
    no tools at all.
    """
    if raw is None:
        return None
    names = [name.strip() for name in raw.split(",") if name.strip()]
    if not names:
        raise ValueError(
            "MACOS_MCP_ENABLED_TOOLS is set but empty; "
            "name at least one tool or unset it to enable all tools"
        )
    # Preserve order, drop duplicates.
    return list(dict.fromkeys(names))


def resolve_tool_removals(
    registered: list[str] | tuple[str, ...],
    enabled: list[str] | None,
    exclude: list[str],
) -> tuple[list[str], list[str]]:
    """Work out which registered tools to remove.

    Returns (removals, unknown_excluded). Unknown names in the allowlist
    are a hard error — a typo there must not silently expose extra tools
    or drop the ones the user asked for. Unknown excluded names keep the
    historical warn-and-continue behaviour, so they are returned for the
    caller to log.
    """
    registered_set = set(registered)
    if enabled is not None:
        unknown = [name for name in enabled if name not in registered_set]
        if unknown:
            raise ValueError(
                f"Unknown tool(s) in enabled tools: {', '.join(unknown)}. "
                f"Available tools: {', '.join(registered)}"
            )
        overlap = [name for name in exclude if name in set(enabled)]
        if overlap:
            raise ValueError(
                f"Tool(s) both enabled and excluded: {', '.join(overlap)}"
            )
    unknown_excluded = [name for name in exclude if name not in registered_set]
    removals = [
        name
        for name in registered
        if name in set(exclude) or (enabled is not None and name not in set(enabled))
    ]
    return removals, unknown_excluded


@dataclass
class MacOSMCPConfig:
    server: ServerConfig = field(default_factory=ServerConfig)
    security: SecurityConfig = field(default_factory=SecurityConfig)
    tools: ToolsConfig = field(default_factory=ToolsConfig)
    source_path: Path | None = None


CONFIG_DIR = Path("~/.macos-mcp").expanduser()
CONFIG_FILE = CONFIG_DIR / "config.toml"


def discover_config_path(explicit_path: str | None) -> Path | None:
    """Find config path using precedence: explicit > ~/.macos-mcp/config.toml."""
    if explicit_path:
        return Path(explicit_path).expanduser()

    if CONFIG_FILE.exists():
        return CONFIG_FILE

    return None


def _list_of_strings(raw: object, key: str) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, list) or not all(isinstance(i, str) for i in raw):
        raise ValueError(f"{key} must be an array of strings")
    return raw


def _strict_bool(raw: object, key: str) -> bool:
    if isinstance(raw, bool):
        return raw
    raise ValueError(f"{key} must be a TOML boolean, not {type(raw).__name__}")


def load_config(path: Path | None) -> MacOSMCPConfig:
    """Load and validate TOML config file. Returns defaults when path is None."""
    cfg = MacOSMCPConfig()
    if path is None:
        return cfg

    if not path.exists():
        raise FileNotFoundError(f"Config file not found: {path}")

    data = tomllib.loads(path.read_text(encoding="utf-8"))

    server = data.get("server", {})
    security = data.get("security", {})

    _VALID_TRANSPORTS = {"stdio", "sse", "streamable-http"}
    if "transport" in server:
        t = str(server["transport"])
        if t not in _VALID_TRANSPORTS:
            raise ValueError(f"server.transport must be one of {_VALID_TRANSPORTS}, got {t!r}")
        cfg.server.transport = t
    if "host" in server:
        cfg.server.host = str(server["host"])
    if "port" in server:
        cfg.server.port = int(server["port"])
    if "allow_insecure_remote" in server:
        cfg.server.allow_insecure_remote = _strict_bool(
            server["allow_insecure_remote"], "server.allow_insecure_remote"
        )
    if "auth_key" in server:
        cfg.server.auth_key = str(server["auth_key"]) or None
    if "ssl_certfile" in server:
        raw = str(server["ssl_certfile"]) or None
        if raw:
            resolved = (path.parent / raw).resolve()
            cfg.server.ssl_certfile = str(resolved)
    if "ssl_keyfile" in server:
        raw = str(server["ssl_keyfile"]) or None
        if raw:
            resolved = (path.parent / raw).resolve()
            cfg.server.ssl_keyfile = str(resolved)

    if "ip_allowlist" in security:
        cfg.security.ip_allowlist = _list_of_strings(security["ip_allowlist"], "security.ip_allowlist")
    if "oauth_client_id" in security:
        cfg.security.oauth_client_id = str(security["oauth_client_id"]) or None
    if "oauth_client_secret" in security:
        cfg.security.oauth_client_secret = str(security["oauth_client_secret"]) or None

    tools = data.get("tools", {})
    if "exclude" in tools:
        cfg.tools.exclude = _list_of_strings(tools["exclude"], "tools.exclude")
    if "enabled" in tools:
        enabled = _list_of_strings(tools["enabled"], "tools.enabled")
        if not enabled:
            raise ValueError(
                "tools.enabled is set but empty; "
                "name at least one tool or remove it to enable all tools"
            )
        cfg.tools.enabled = list(dict.fromkeys(enabled))

    cfg.source_path = path
    return cfg


def write_config(cfg: MacOSMCPConfig, path: Path) -> None:
    """Serialize *cfg* to TOML at *path*, writing only non-default values."""
    lines: list[str] = []

    sd, dd = cfg.server, ServerConfig()
    server_lines: list[str] = []
    if sd.transport != dd.transport:
        server_lines.append(f'transport = "{sd.transport}"')
    if sd.host != dd.host:
        server_lines.append(f'host = "{sd.host}"')
    if sd.port != dd.port:
        server_lines.append(f'port = {sd.port}')
    if sd.allow_insecure_remote:
        server_lines.append('allow_insecure_remote = true')
    if sd.auth_key:
        server_lines.append(f'auth_key = "{sd.auth_key}"')
    if sd.ssl_certfile:
        server_lines.append(f'ssl_certfile = "{sd.ssl_certfile}"')
    if sd.ssl_keyfile:
        server_lines.append(f'ssl_keyfile = "{sd.ssl_keyfile}"')
    if server_lines:
        lines += ['[server]'] + server_lines + ['']

    sec = cfg.security
    sec_lines: list[str] = []
    if sec.ip_allowlist:
        items = ', '.join(f'"{ip}"' for ip in sec.ip_allowlist)
        sec_lines.append(f'ip_allowlist = [{items}]')
    if sec.oauth_client_id:
        sec_lines.append(f'oauth_client_id = "{sec.oauth_client_id}"')
    if sec.oauth_client_secret:
        sec_lines.append(f'oauth_client_secret = "{sec.oauth_client_secret}"')
    if sec_lines:
        lines += ['[security]'] + sec_lines + ['']

    if cfg.tools.exclude or cfg.tools.enabled:
        lines += ['[tools]']
        if cfg.tools.enabled:
            items = ', '.join(f'"{t}"' for t in cfg.tools.enabled)
            lines.append(f'enabled = [{items}]')
        if cfg.tools.exclude:
            items = ', '.join(f'"{t}"' for t in cfg.tools.exclude)
            lines.append(f'exclude = [{items}]')
        lines.append('')

    path.write_text('\n'.join(lines), encoding='utf-8')
