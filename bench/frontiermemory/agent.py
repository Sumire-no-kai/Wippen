"""Harbor v0.24.0 installed agent for FrontierMemory's generation phase."""

from decimal import Decimal
from pathlib import Path
from tempfile import NamedTemporaryFile

from harbor.agents.capabilities import AgentCapabilities
from harbor.agents.installed.base import BaseInstalledAgent
from harbor.agents.options import InstalledAgentOptions
from harbor.models.trajectories.trajectory import Trajectory
from harbor.utils.env import resolve_env_vars

from bench.harbor.results import post_run_fields
from bench.harbor.wiring import install_command, install_requirement
from .trajectory import trajectory
from .wiring import EFFORT, KEY, MODEL, configure_command, generation_command


class MemoryOptions(InstalledAgentOptions):
    wippen_commit: str | None = None
    max_cost: Decimal | None = None


class WippenMemoryAgent(BaseInstalledAgent):
    capabilities = AgentCapabilities(atif=True, reasoning_effort=True)
    options_model = MemoryOptions

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.options.skip_install or self.model_name != MODEL or self.options.reasoning_effort != EFFORT:
            raise ValueError(f"Use a pinned Wippen install of {MODEL} at {EFFORT} effort.")
        if self.options.max_cost is not None and (not self.options.max_cost.is_finite() or self.options.max_cost < 0):
            raise ValueError("Wippen max_cost must be a finite nonnegative USD amount.")
        self.requirement = install_requirement(None, self.options.wippen_commit)

    @staticmethod
    def name() -> str:
        return "wippen-frontier-memory"

    def version(self) -> str:
        return self.options.wippen_commit

    async def install(self, environment) -> None:
        await self.ensure_system_dependencies(environment, ("curl", "bash", "build_tools", "git"))
        result = await self.exec_as_agent(environment, command=(
            install_command(self.requirement) + " && " + configure_command(self.environment_logs_dir)
        ))
        if result.return_code:
            raise RuntimeError("Could not install the pinned Wippen memory agent.")

    async def run(self, instruction, environment, context) -> None:
        credential = resolve_env_vars(self._extra_env).get(KEY) or self._get_env(KEY)
        if not credential:
            raise ValueError(f"{KEY} is required for the Wippen memory agent.")
        await self.exec_as_agent(environment, command=generation_command(
            instruction, self.environment_logs_dir, self.options.max_cost), env={KEY: credential})

    def populate_context_post_run(self, context) -> None:
        fields = post_run_fields(self.logs_dir)
        for key, value in fields.items():
            setattr(context, key, value)
        metadata = fields.get("metadata") or {}
        if (native := metadata.get("wippen_event_log")) is None:
            return
        output = self.logs_dir / "trajectory.json"
        try:
            data = Trajectory.model_validate(trajectory(self.logs_dir / native, self.version(), fields))
            temp = None
            try:
                with NamedTemporaryFile(mode="w", encoding="utf-8", dir=output.parent, delete=False) as stream:
                    temp = Path(stream.name)
                    stream.write(data.model_dump_json(indent=2, exclude_none=True))
                temp.replace(output)
            finally:
                if temp is not None:
                    temp.unlink(missing_ok=True)
        except (OSError, ValueError, TypeError, KeyError) as exc:
            context.metadata = {**metadata, "wippen_trajectory_error": type(exc).__name__}
