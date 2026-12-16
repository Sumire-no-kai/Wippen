"""Build portable install and one-shot commands without importing Harbor."""

import re
import shlex
from pathlib import PurePosixPath

from wippen.providers.reasoning import OPENROUTER_BENCHMARK_MODELS, OPENROUTER_MESSAGES_URL, supports_gemini_effort

HARBOR_VERSION = "0.28.0"
PYTHON_VERSION = "3.13"
WIPPEN_REPOSITORY = "https://github.com/Sumire-no-kai/Wippen.git"
DEFAULT_TOOL_PATH = 'export PATH="$HOME/.local/bin:$PATH"'
ROUTES = {
    "openai": ("--provider", "openai"),
    "anthropic": ("--provider", "anthropic"),
    "gemini": ("--provider", "gemini"),
    "google": ("--provider", "gemini"),
    "deepseek": ("--preset", "deepseek"),
    "kimi": ("--preset", "kimi"),
    "moonshot": ("--preset", "kimi"),
    "chat-completions": ("--provider", "chat-completions"),
}
EFFORTS = ("low", "medium", "high", "xhigh", "max")


def model_flags(name: str | None, effort: str | None = None) -> tuple[str, ...]:
    """Select an explicit Wippen route from Harbor's provider/model notation."""
    provider, _, model = (name or "").partition("/")
    if provider == "openrouter":
        if model not in OPENROUTER_BENCHMARK_MODELS or effort != "max":
            raise ValueError(f"Wippen does not support reasoning effort {effort!r} for {name!r}. "
                             "OpenRouter Messages requires a verified benchmark model at max.")
        return ("--provider", "anthropic", "--base-url", OPENROUTER_MESSAGES_URL, "--model", model,
                "--reasoning-effort", effort)
    if provider not in ROUTES or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]*", model):
        raise ValueError("Use a supported provider/model name for Wippen.")
    flags = (*ROUTES[provider], "--model", model)
    if effort is None:
        return flags
    if provider in {"gemini", "google"}:
        allowed = supports_gemini_effort(model, effort)
    else:
        allowed = provider in {"openai", "anthropic"} and effort in EFFORTS
    if not allowed:
        raise ValueError(f"Wippen does not support reasoning effort {effort!r} for {name!r}.")
    return (*flags, "--reasoning-effort", effort)


def context_flags(context_window: int | None, compact_at: int | None) -> tuple[str, ...]:
    """Pass optional context settings through to Wippen's own flags.

    `compact_at` exists for controlled experiments, such as compacting before a
    provider's long-prompt price tier. Comparison runs leave it unset so that
    each harness keeps its own compaction policy.
    """
    flags: tuple[str, ...] = ()
    for flag, value in (("--context-window", context_window), ("--compact-at", compact_at)):
        if value is None:
            continue
        if value < 1:
            raise ValueError(f"Wippen {flag.removeprefix('--').replace('-', '_')} must be positive.")
        flags += (flag, str(value))
    return flags


def install_requirement(version: str | None, commit: str | None) -> str:
    """Require one reproducible distribution source instead of a moving install target."""
    if version and not commit and re.fullmatch(r"\d+(?:\.\d+)+(?:[A-Za-z0-9.+-]*)", version):
        return f"wippen=={version}"
    if commit and not version and re.fullmatch(r"[0-9a-f]{40}", commit):
        return f"git+{WIPPEN_REPOSITORY}@{commit}"
    raise ValueError("Set one explicit wippen_version or full wippen_commit.")


def install_command(requirement: str) -> str:
    """Use an independent Python even when system packages use an older one."""
    return (
        f'{DEFAULT_TOOL_PATH}; '
        'if ! command -v uv >/dev/null 2>&1; then curl -LsSf https://astral.sh/uv/install.sh | sh; fi && '
        f'{DEFAULT_TOOL_PATH} && uv python install {PYTHON_VERSION} && '
        f'uv tool install --python {PYTHON_VERSION} {shlex.quote(requirement)} && wippen --version'
    )


def run_command(flags: tuple[str, ...], instruction: str, logs: PurePosixPath) -> str:
    """Keep the native artifacts in the agent log mount and task text in one argv slot.

    The task's own file-mode defaults stay as the image sets them: every command
    the agent runs inherits this shell, and Wippen already creates its logs
    with private permissions.
    """
    result = shlex.quote(str(logs / "wippen.stdout.json"))
    stderr = shlex.quote(str(logs / "wippen.stderr.log"))
    command = shlex.join(("wippen", "--container-trusted", *flags, "--", instruction))
    return (
        f'{DEFAULT_TOOL_PATH}; export XDG_STATE_HOME={shlex.quote(str(logs))}; '
        f'exec {command} </dev/null > {result} 2> {stderr}'
    )
