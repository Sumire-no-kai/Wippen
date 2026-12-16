"""Harbor v0.28.0 adapter. This module is used only in Harbor's host process."""

import json
from pathlib import Path
import re
from urllib.parse import urlsplit

from harbor.agents.capabilities import AgentCapabilities
from harbor.agents.installed.base import BaseInstalledAgent
from harbor.agents.options import InstalledAgentOptions
from harbor.utils.env import resolve_env_vars

from .results import post_run_fields
from .wiring import DEFAULT_TOOL_PATH, context_flags, install_command, install_requirement, model_flags, run_command


def extension_flags(skills_dir, servers):
    """Only accept task-local services in the trusted benchmark container."""
    flags = []
    if skills_dir:
        flags.extend(("--skill-dir", str(skills_dir)))
    for server in servers:
        if server.headers:
            raise ValueError("Harbor MCP headers are unsupported.")
        if server.transport == "stdio":
            config = dict(transport="stdio", command=server.command, args=server.args)
        elif server.transport in ("sse", "streamable-http"):
            if any(c.isspace() or ord(c) < 32 or c == "\\" for c in server.url):
                raise ValueError("Invalid MCP service URL.")
            url = urlsplit(server.url)
            if (url.scheme not in ("http", "https") or url.username is not None or url.query or url.fragment
                    or not re.fullmatch(r"[a-z][a-z0-9_-]*", url.hostname or "") or not url.port):
                raise ValueError("Expected a Docker MCP service name and explicit port without credentials.")
            bridge = Path(__file__).with_name("mcp_bridge.py").read_text(encoding="utf-8")
            # Use the same SDK as the pinned trial. Pass data as positional
            # arguments, never interpolate task values into shell source.
            launcher = 'exec "$(uv tool dir)/wippen/bin/python" -I -c "$@"'
            config = dict(transport="stdio", command="sh",
                          args=["-c", launcher, "mcp-bridge", bridge, server.transport, server.url])
        else:
            raise ValueError("Unsupported Harbor MCP transport.")
        flags.extend(("--mcp-server", f"{server.name}={json.dumps(config)}"))
    return tuple(flags)


class WippenOptions(InstalledAgentOptions):
    wippen_version: str | None = None
    wippen_commit: str | None = None
    probe_runtime: bool = False
    context_window: int | None = None
    compact_at: int | None = None


class WippenAgent(BaseInstalledAgent):
    options_model = WippenOptions
    capabilities = AgentCapabilities(reasoning_effort=True, skills=True, mcp_servers=True)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.options.skip_install:
            raise ValueError("Wippen requires a pinned trial install.")
        self._requirement = install_requirement(self.options.wippen_version, self.options.wippen_commit)
        self._arguments = ("--fake",) if self.options.probe_runtime else (
            *model_flags(self.model_name, self.options.reasoning_effort),
            *context_flags(self.options.context_window, self.options.compact_at),
        )
        self._arguments += extension_flags(self.skills_dir, self.mcp_servers)

    @staticmethod
    def name() -> str:
        return "wippen"

    def get_version_command(self) -> str:
        return DEFAULT_TOOL_PATH + "; wippen --version"

    async def install(self, environment) -> None:
        await self.ensure_system_dependencies(environment, ("curl", "bash", "build_tools", "git"))
        await self.exec_as_agent(environment, command=install_command(self._requirement))

    async def run(self, instruction, environment, context) -> None:
        await self.exec_as_agent(
            environment, command=run_command(self._arguments, instruction, self.environment_logs_dir),
            env=resolve_env_vars(self._extra_env),
        )

    def populate_context_post_run(self, context) -> None:
        fields = post_run_fields(self.logs_dir)
        for key, value in fields.items():
            setattr(context, key, value)
        metadata = fields.get("metadata") or {}
        for key in ("wippen_metrics_error", "wippen_audit_error"):
            if key in metadata:
                self.logger.warning(f"Wippen {key}: {metadata[key]}")
