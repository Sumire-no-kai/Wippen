"""Harbor v0.28.0 adapter. This module is used only in Harbor's host process."""

import os
import tempfile
from pathlib import Path

from harbor.agents.capabilities import AgentCapabilities
from harbor.agents.installed.base import BaseInstalledAgent
from harbor.agents.options import InstalledAgentOptions
from harbor.utils.env import resolve_env_vars

from wippen.repl.audit import audit_rows
from .results import trial_metrics
from .wiring import DEFAULT_TOOL_PATH, install_command, install_requirement, model_flags, run_command


class WippenOptions(InstalledAgentOptions):
    wippen_version: str | None = None
    wippen_commit: str | None = None
    probe_runtime: bool = False
    context_window: int | None = None


class WippenAgent(BaseInstalledAgent):
    options_model = WippenOptions
    capabilities = AgentCapabilities(reasoning_effort=True)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.options.skip_install:
            raise ValueError("Wippen requires a pinned trial install.")
        self._requirement = install_requirement(self.options.wippen_version, self.options.wippen_commit)
        self._arguments = ("--fake",) if self.options.probe_runtime else model_flags(
            self.model_name, self.options.reasoning_effort,
        )
        if self.options.context_window is not None and not self.options.probe_runtime:
            if self.options.context_window < 1:
                raise ValueError("Wippen context_window must be positive.")
            self._arguments += ("--context-window", str(self.options.context_window))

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
        root, values = trial_metrics(self.logs_dir / "wippen")
        if root is None:
            return
        for key, value in values.items():
            setattr(context, key, value)
        lines = audit_rows(root, limit=None, allow_partial=True)
        # Publish the derived view beside the downloaded source log. The log
        # remains the durable audit record if a runtime ends before sync.
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.logs_dir, delete=False) as stream:
            path = Path(stream.name)
            try:
                stream.write("".join(line + "\n" for line in lines))
                stream.close()
                os.replace(path, self.logs_dir / "wippen.audit.txt")
            finally:
                path.unlink(missing_ok=True)
