"""Build an isolated generic memory-generation invocation."""

import json
import shlex
from decimal import Decimal
from pathlib import PurePosixPath

from bench.harbor.wiring import DEFAULT_TOOL_PATH
from wippen.tools.subagents import SPAWN_TOOL_NAMES

MODEL = "anthropic/claude-haiku-5-5"
EFFORT = "max"
KEY = "ANTHROPIC_API_KEY"


def configure_command(logs: PurePosixPath) -> str:
    config = shlex.quote(str(logs / "wippen-config" / "wippen"))
    settings = json.dumps({
        "model_catalog_refresh": False,
        "permission_rules": [{"action": name, "effect": "deny"} for name in sorted(SPAWN_TOOL_NAMES)],
    })
    return f"umask 077 && mkdir -p {config} && printf '%s\\n' {shlex.quote(settings)} > {config}/config.json"


def generation_command(instruction: str, logs: PurePosixPath, max_cost: Decimal | None) -> str:
    config = shlex.quote(str(logs / "wippen-config"))
    options = () if max_cost is None else ("--max-cost", format(max_cost, "f"))
    command = shlex.join((
        "wippen", "--container-trusted", "--temporary", "--workdir", "/memory",
        "--add-dir", "/evidence/inputs", "--provider", "anthropic", "--model", MODEL.split("/", 1)[1],
        "--reasoning-effort", EFFORT, *options, "--", instruction,
    ))
    state = shlex.quote(str(logs))
    output = shlex.quote(str(logs / "wippen.stdout.json"))
    errors = shlex.quote(str(logs / "wippen.stderr.log"))
    return (f"{DEFAULT_TOOL_PATH}; export XDG_CONFIG_HOME={config} XDG_STATE_HOME={state}; "
            f"unset ANTHROPIC_BASE_URL ANTHROPIC_AUTH_TOKEN; exec {command} </dev/null > {output} 2> {errors}")
