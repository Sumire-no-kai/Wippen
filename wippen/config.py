"""Resolve user, project, and command-line settings for a session."""

import json
import re
import stat
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from .paths import user_directory
from .providers.presets import CHAT_PRESETS
from .safety.hook_settings import PreToolHook
from .safety.outbound_policy import Destination
from .safety.policy import MODES, PATH_ACTIONS, PermissionPolicy, Rule
from .tools.workspace import is_environment_path

PROVIDERS = ("anthropic", "openai", "chat-completions", "gemini")
Source = Literal["default", "user", "project", "cli", "session"]
_RUN_DEFAULTS: dict[str, object] = {
    "provider": None,
    "preset": None,
    "model": None,
    "base_url": None,
    # No limit unless a layer sets one (author's decision, 2026-12-01).
    "max_turns": None,
    "token_budget": None,
    "child_max_turns": None,
    "child_token_budget": None,
    "child_timeout": None,
    "child_depth": 1,
    "child_concurrency": 6,
    "max_cost": None,
    "max_output_tokens": None,
    "context_window": None,
    "compact_after_turn": None,
    "compact_at": None,
    "clear_old_at": None,
    # None caches on Anthropic's own endpoint and leaves other Messages
    # endpoints, which may reject the field, to an explicit choice.
    "anthropic_prompt_cache": None,
    "model_catalog_refresh": True,
}
_NAME = re.compile(r"[A-Za-z0-9_-]+")
_EXTENSION_FOLDERS = {"skill_dirs": "skills", "command_dirs": "commands"}


class ConfigError(ValueError):
    """An invalid setting that is safe to report without its value."""


@dataclass(frozen=True)
class MCPServerConfig:
    """One complete server definition and the scope that provided it."""

    name: str
    source: Source
    transport: Literal["stdio", "streamable-http"]
    command: str | None = None
    args: tuple[str, ...] = ()
    url: str | None = None


@dataclass(frozen=True)
class MemorySettings:
    """Independent opt-outs or project limits for cross-session memory."""

    read: Literal["off", "project", "all"] = "all"
    write: Literal["off", "project", "all"] = "all"


@dataclass(frozen=True)
class RuntimeConfig:
    """Resolved run settings and the inputs available to extension discovery."""

    options: dict[str, object]
    sources: dict[str, Source]
    user_base_url: str | None
    mcp_servers: tuple[MCPServerConfig, ...]
    skill_dirs: tuple[Path, ...]
    command_dirs: tuple[Path, ...]
    workspace_dirs: tuple[tuple[Path, Source], ...] = ()
    policy: PermissionPolicy = PermissionPolicy()
    private_paths: tuple[Path, ...] = ()
    shell_sandbox: bool = True
    update_check: bool = True
    network_allow: tuple[Destination, ...] = ()
    project_network_allow: tuple[tuple[Path, tuple[Destination, ...]], ...] = ()

    user_hooks: tuple[PreToolHook, ...] = ()
    project_hooks: tuple[PreToolHook, ...] = ()
    memory: MemorySettings = MemorySettings()

    def allowed_mcp_servers(self, allowed_project: Sequence[str]) -> tuple[MCPServerConfig, ...]:
        """Return servers eligible to start. Project definitions require per-run consent."""
        return tuple(
            server for server in self.mcp_servers
            if server.source != "project" or server.name in allowed_project
        )

    def log_data(self, endpoint: str, allowed_project: Sequence[str]) -> dict[str, object]:
        """Record settings and origins without copying commands or endpoint credentials."""
        allowed = {server.name for server in self.allowed_mcp_servers(allowed_project)}
        return {
            "sources": self.sources,
            "shell_sandbox": self.shell_sandbox,
            "endpoint_origin": endpoint_origin(endpoint),
            "skill_dirs": [str(directory) for directory in self.skill_dirs],
            "command_dirs": [str(directory) for directory in self.command_dirs],
            "workspace_dirs": [{"path": str(path), "source": source} for path, source in self.workspace_dirs],
            "mcp_servers": [
                {
                    "name": server.name, "source": server.source,
                    "transport": server.transport, "eligible": server.name in allowed,
                }
                for server in self.mcp_servers
            ],
        }


def endpoint_origin(url: str) -> str:
    """Return an HTTP(S) origin, excluding its user info, path, and query."""
    try:
        parts = urlsplit(url)
        port = parts.port
        hostname = parts.hostname
        if parts.scheme not in {"http", "https"} or not hostname or any(
            c.isspace() or ord(c) < 32 or c in "\\%" for c in hostname
        ):
            raise ValueError
    except ValueError as exc:
        raise ConfigError("Use an absolute HTTP or HTTPS endpoint URL.") from exc
    host = f"[{hostname}]" if ":" in hostname else hostname
    default_port = 443 if parts.scheme == "https" else 80
    return f"{parts.scheme}://{host}" if port is None or port == default_port else f"{parts.scheme}://{host}:{port}"


def _config_url(value: object) -> str:
    """Validate a file-supplied endpoint without exposing its value in errors."""
    if not isinstance(value, str) or any(c.isspace() or ord(c) < 32 or c == "\\" for c in value):
        raise ConfigError("Use an absolute HTTP or HTTPS endpoint URL.")
    endpoint_origin(value)
    parts = urlsplit(value)
    if parts.username is not None or parts.password is not None or parts.query or parts.fragment:
        raise ConfigError("Endpoint URLs in configuration cannot contain credentials, queries, or fragments.")
    return value


def _directory(path: str, relative_to: Path) -> Path:
    """Resolve an extension directory relative to the layer that declared it."""
    try:
        item = Path(path).expanduser()
        return (relative_to / item).resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        raise ConfigError("Cannot resolve a configured extension directory.") from exc


def _project_path(path: str | Path, root: Path, label: str, *, relative_to: Path | None = None) -> Path:
    """Keep each project's own config and declared extensions inside its root."""
    canonical = _directory(str(path), relative_to or root)
    if not canonical.is_relative_to(root):
        raise ConfigError(f"Project {label} must stay inside its working directory.")
    if is_environment_path(Path(path)) or is_environment_path(canonical):
        raise ConfigError(f"Project {label} cannot use an environment file.")
    return canonical


def _string_list(value: object, label: str, *, allow_empty_entries: bool = False) -> list[str]:
    if not isinstance(value, list) or not all(
        isinstance(item, str) and (allow_empty_entries or item.strip()) and "\0" not in item for item in value
    ):
        raise ConfigError(f"{label} must be a list of strings.")
    return value


def _mcp_server(name: str, item: object, source: Source) -> MCPServerConfig:
    """Validate one transport and retain the definition's approval origin."""
    if not _NAME.fullmatch(name):
        raise ConfigError("MCP names may contain only letters, digits, hyphens, and underscores.")
    if not isinstance(item, dict):
        raise ConfigError(f"MCP server '{name}' must be an object.")
    transport = item.get("transport")
    if transport == "stdio":
        if set(item) - {"transport", "command", "args"}:
            raise ConfigError(f"MCP server '{name}' has unsupported stdio settings.")
        command = item.get("command")
        if not isinstance(command, str) or not command.strip() or "\0" in command:
            raise ConfigError(f"MCP server '{name}' needs a nonempty command.")
        args = _string_list(item.get("args", []), f"MCP args for '{name}'", allow_empty_entries=True)
        return MCPServerConfig(name, source, "stdio", command=command, args=tuple(args))
    if transport == "streamable-http":
        if set(item) - {"transport", "url"}:
            raise ConfigError(f"MCP server '{name}' has unsupported HTTP settings.")
        return MCPServerConfig(name, source, "streamable-http", url=_config_url(item.get("url")))
    raise ConfigError(f"MCP server '{name}' must use stdio or streamable-http.")


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    """Reject duplicates before JSON decoding can overwrite a definition."""
    result = {}
    for key, value in pairs:
        if key in result:
            raise ConfigError("Duplicate keys are not allowed in settings.")
        result[key] = value
    return result


def _read_layer(path: Path) -> dict:
    try:
        if not stat.S_ISREG(path.stat().st_mode):
            raise ConfigError("Configuration must be a regular file.")
        payload = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_object)
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeError, ValueError, RecursionError) as exc:
        raise ConfigError(f"Cannot read a valid JSON configuration from {path}.") from exc
    if not isinstance(payload, dict):
        raise ConfigError(f"The configuration at {path} must be an object.")
    return payload


def _validate_run_options(layer: Mapping[str, object]) -> None:
    if "provider" in layer and "preset" in layer:
        raise ConfigError("Set either provider or preset within one configuration layer.")
    for key in _RUN_DEFAULTS.keys() & layer.keys():
        value = layer[key]
        if key in {"provider", "preset", "model", "base_url"}:
            if not isinstance(value, str) or not value.strip() or "\0" in value:
                raise ConfigError(f"{key} must be a nonempty string.")
            if key == "provider" and value not in PROVIDERS:
                raise ConfigError("Unknown provider in configuration.")
            if key == "preset" and value not in CHAT_PRESETS:
                raise ConfigError("Unknown preset in configuration.")
        elif key in {"anthropic_prompt_cache", "model_catalog_refresh"}:
            if type(value) is not bool:
                raise ConfigError(f"{key} must be a boolean.")
        elif key == "max_cost":
            parse_cost_limit(value)
        elif type(value) is not int:
            raise ConfigError(f"{key} must be an integer.")
        elif key in {"child_depth", "child_concurrency"} and value < 1:
            raise ConfigError(f"{key} must be at least 1.")
        elif key == "child_max_turns" and value < 1:
            raise ConfigError("child_max_turns (--child-max-turns) must be at least 1.")


def parse_cost_limit(value: object) -> Decimal:
    """Accept a finite nonnegative USD amount from CLI or JSON settings."""
    try:
        amount = Decimal(str(value))
    except InvalidOperation as exc:
        raise ConfigError("max_cost must be a nonnegative USD amount.") from exc
    if not amount.is_finite() or amount < 0:
        raise ConfigError("max_cost must be a nonnegative USD amount.")
    return amount


def _user_directory() -> Path:
    return user_directory("config")


def _pre_tool_hooks(value: object) -> tuple[PreToolHook, ...]:
    """Parse a complete hook list without putting its values in diagnostics."""
    if not isinstance(value, dict) or set(value) != {"pre_tool"} or not isinstance(value["pre_tool"], list):
        raise ConfigError("hooks must contain a pre_tool list.")
    hooks = []
    for item in value["pre_tool"]:
        if not isinstance(item, dict) or set(item) - {"name", "tool", "argv"} or not {"tool", "argv"} <= item.keys():
            raise ConfigError("Each pre-tool hook needs a tool and an argv list.")
        tool, argv = item["tool"], item["argv"]
        if not isinstance(tool, str) or (tool != "*" and not _NAME.fullmatch(tool)):
            raise ConfigError("Use an exact tool name or * for each pre-tool hook.")
        if (not isinstance(argv, list) or not argv
                or not all(isinstance(part, str) and "\0" not in part for part in argv)
                or not argv[0].strip() or argv[0].startswith("-")):
            raise ConfigError("Each hook argv needs an executable followed by string arguments.")
        name = item.get("name")
        if name is not None and (not isinstance(name, str) or len(name) > 64 or not _NAME.fullmatch(name)):
            raise ConfigError("A hook name must be 1–64 letters, digits, underscores or hyphens.")
        hooks.append(PreToolHook(tool, tuple(argv), name))
    return tuple(hooks)


def load_config(
    workdir: Path,
    overrides: Mapping[str, object],
    *,
    additional_roots: Sequence[Path] = (),
) -> RuntimeConfig:
    """Resolve an ordered set of opted-in project layers, keeping their trust gates."""
    workdir = _directory(".", workdir)
    user = _user_directory()
    project = workdir / ".wippen"
    options = _RUN_DEFAULTS.copy()
    sources: dict[str, Source] = dict.fromkeys((*_RUN_DEFAULTS, *_EXTENSION_FOLDERS), "default")
    servers: dict[str, MCPServerConfig] = {}
    extension_dirs = {
        key: (user / folder, project / folder) for key, folder in _EXTENSION_FOLDERS.items()
    }
    attached_dirs: dict[str, list[Path]] = {key: [] for key in _EXTENSION_FOLDERS}
    user_base_url = None
    workspace_dirs: list[tuple[Path, Source]] = []
    shell_sandbox = True
    update_check = True
    mode = "default"
    rules: list[Rule] = []
    private_paths: list[Path] = []
    network_allow = ()
    project_network_allow = []
    user_hooks, project_hooks = (), ()
    memory = MemorySettings()
    user_layer = _read_layer(user / "config.json")
    layers: list[tuple[Source, Path, Mapping[str, object]]] = [("user", user, user_layer)]
    attached = dict.fromkeys(_directory(str(root), Path.cwd()) for root in additional_roots)
    attached.pop(workdir, None)
    for root in (*attached, workdir):
        directory = root / ".wippen"
        layer = _read_layer(_project_path(directory / "config.json", root, "configuration"))
        layers.append(("project", directory, layer))
        if root != workdir:
            for key, folder in _EXTENSION_FOLDERS.items():
                paths = _string_list(layer.get(key, [folder]), key)
                if key not in overrides:
                    attached_dirs[key].extend(_project_path(path, root, key, relative_to=directory) for path in paths)
    layers.append(("cli", workdir, overrides))
    for source, directory, layer in layers:
        extra = layer.keys() - _RUN_DEFAULTS.keys() - _EXTENSION_FOLDERS.keys() - {
            "mcp_servers", "workspace_dirs", "permission_mode", "permission_rules", "private_paths", "shell_sandbox", "offline_shell", "update_check", "network_allow", "hooks", "memory",
        }
        if extra:
            raise ConfigError(f"Unsupported settings in the {source} layer. See the documented setting names.")
        _validate_run_options(layer)
        if source != "cli" and "base_url" in layer:
            base_url = _config_url(layer["base_url"])
            if source == "user":
                user_base_url = base_url
        for key, value in layer.items():
            if key in _RUN_DEFAULTS:
                if source == "project" and key in {"child_depth", "child_concurrency"}:
                    raise ConfigError(f"Set {key} in user configuration or on the command line.")
                options[key] = parse_cost_limit(value) if key == "max_cost" else value
                sources[key] = source
            elif key in {"shell_sandbox", "offline_shell"}:
                if source != "user" or type(value) is not bool:
                    raise ConfigError("Set shell_sandbox to true or false in the user configuration.")
                if key == "shell_sandbox" or "shell_sandbox" not in layer:
                    shell_sandbox = value
            elif key == "update_check":
                if source != "user" or type(value) is not bool:
                    raise ConfigError("Set update_check to true or false in the user configuration.")
                update_check = value
            elif key == "memory":
                if (source != "user" or not isinstance(value, dict)
                        or value.keys() - {"recall_past_sessions", "read", "write"}
                        or type(value.get("recall_past_sessions", False)) is not bool
                        or any(value.get(name, "all") not in ("off", "project", "all") for name in ("read", "write"))):
                    raise ConfigError("Set memory.read and memory.write to off, project or all in user configuration.")
                default_scope = "all" if value.get("recall_past_sessions", True) else "off"
                memory = MemorySettings(value.get("read", default_scope), value.get("write", default_scope))
            elif key == "hooks":
                if source == "user":
                    user_hooks = _pre_tool_hooks(value)
                elif source == "project" and directory == project:
                    project_hooks = _pre_tool_hooks(value)
            elif key == "network_allow":
                try:
                    destinations = tuple(dict.fromkeys(
                        Destination.from_authority(item) for item in _string_list(value, key)
                    ))
                except ValueError as exc:
                    raise ConfigError("network_allow requires exact host:port entries.") from exc
                if source == "user":
                    network_allow = destinations
                elif source == "project":
                    project_network_allow.append((directory.parent.resolve(), destinations))
                else:
                    raise ConfigError("Set network_allow in user or project configuration.")
            elif key == "private_paths":
                private_paths.extend(_directory(name, directory) for name in _string_list(value, key))
            elif key == "permission_mode":
                if source == "project" or value not in MODES:
                    raise ConfigError("Set permission_mode in user configuration to default, auto-accept-edits or plan.")
                mode = value
            elif key == "permission_rules":
                if not isinstance(value, list):
                    raise ConfigError("permission_rules must be a list of rules.")
                for rule in value:
                    if (not isinstance(rule, dict) or set(rule) - {"action", "effect", "resource"}
                            or not isinstance(rule.get("action"), str) or not _NAME.fullmatch(rule["action"])
                            or rule.get("effect") not in ("deny", "ask", "allow")):
                        raise ConfigError("Each permission rule needs an action and an allow, ask or deny effect.")
                    if source == "project" and rule["effect"] == "allow":
                        raise ConfigError("Project permission rules may only ask or deny.")
                    resource = None
                    if "resource" in rule:
                        if (rule["action"] not in PATH_ACTIONS or not isinstance(rule["resource"], str)
                                or not rule["resource"].strip()):
                            raise ConfigError("A resource must name a path for a file tool or a shell working directory.")
                        resource = _directory(rule["resource"], directory)
                    rules.append(Rule(rule["action"], rule["effect"], resource))
            elif key == "mcp_servers":
                if not isinstance(value, dict):
                    raise ConfigError(f"mcp_servers in the {source} layer must be a mapping.")
                servers.update({name: _mcp_server(name, spec, source) for name, spec in value.items()})
            elif key == "workspace_dirs":
                workspace_dirs.extend((directory / Path(path).expanduser(), source) for path in _string_list(value, key))
            elif source != "project" or directory == project:
                paths = _string_list(value, key)
                if source == "project":
                    if key in overrides:
                        continue
                    extension_dirs[key] = tuple(_project_path(path, workdir, key, relative_to=directory) for path in paths)
                else:
                    extension_dirs[key] = tuple(_directory(path, directory) for path in paths)
                sources[key] = source
        for supplied, replaced in (("provider", "preset"), ("preset", "provider")):
            if supplied in layer:
                options[replaced] = None
                sources[replaced] = source

    for key, dirs in extension_dirs.items():
        if sources[key] == "cli":
            continue
        # The existing user/primary list retains its precedence. Each opted-in
        # root contributes its own discovery paths between those two scopes.
        first_project = {"default": 1, "project": 0, "user": len(dirs)}[sources[key]]
        project_dirs = tuple(_project_path(path, workdir, key) for path in dirs[first_project:])
        extension_dirs[key] = dirs[:first_project] + tuple(attached_dirs[key]) + project_dirs

    # An endpoint trusted for one credential scope cannot silently authorize
    # another. Only an explicit CLI selection may pair an unscoped user URL.
    user_protocol = (user_layer.get("provider"), user_layer.get("preset"))
    effective_protocol = (options["provider"], options["preset"])
    cli_selected = "cli" in (sources["provider"], sources["preset"])
    if user_protocol != effective_protocol and not (user_protocol == (None, None) and cli_selected):
        user_base_url = None
        if sources["base_url"] == "user":
            options["base_url"] = None
            sources["base_url"] = "default"

    return RuntimeConfig(
        options, sources, user_base_url, tuple(servers.values()), extension_dirs["skill_dirs"],
        extension_dirs["command_dirs"], tuple(workspace_dirs), PermissionPolicy(mode, tuple(rules)), tuple(private_paths), shell_sandbox,
        update_check, network_allow, tuple(project_network_allow), user_hooks, project_hooks, memory,
    )


def cli_overrides(values: Mapping[str, object], mcp_entries: Sequence[str]) -> dict[str, object]:
    """Collect explicit CLI overrides and decode repeated NAME=JSON definitions."""
    overrides = {
        key: value for key, value in values.items()
        if key in _RUN_DEFAULTS.keys() | {"skill_dirs", "command_dirs"} and value is not None
    }
    servers = {}
    for entry in mcp_entries:
        name, separator, body = entry.partition("=")
        if not separator or not _NAME.fullmatch(name) or name in servers:
            raise ConfigError("Use --mcp-server NAME=JSON once per server.")
        try:
            servers[name] = json.loads(body, object_pairs_hook=_unique_object)
        except ValueError as exc:
            raise ConfigError("Use a valid JSON object with --mcp-server.") from exc
    if servers:
        overrides["mcp_servers"] = servers
    return overrides
