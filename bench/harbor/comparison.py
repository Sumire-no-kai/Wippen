"""Fixed Stage 5 cohorts and the only trial data retained by the runner."""

from datetime import datetime
import json
from pathlib import Path

from .results import job_spend

COHORTS = json.loads(Path(__file__).with_name("cohorts.json").read_text(encoding="utf-8"))
SAMPLES = 5
MODELS = {
    "openai/gpt-6.2-sol": "OPENAI_API_KEY",
    "anthropic/claude-haiku-5-5": "ANTHROPIC_API_KEY",
}
# An exception name is still untrusted text. Never forward arbitrary strings
# even from a field whose normal value is a class name.
ERRORS = frozenset({
    "AgentTimeoutError", "VerifierTimeoutError", "EnvironmentStartTimeoutError",
    "EnvironmentBuildTimeoutError", "AgentSetupTimeoutError", "TimeoutError",
    "CancelledError", "RuntimeError", "ValueError", "FileNotFoundError",
    "RewardFileNotFoundError", "RewardFileEmptyError", "ConnectionError",
})


def tasks(part: str) -> list[str]:
    return [task for names in COHORTS[part].values() for task in names]


def count(value):
    return value if type(value) is int and value >= 0 else None


def outcome(result: dict) -> tuple[int | None, str | None]:
    failure = result.get("exception_info")
    if failure is not None:
        name = failure.get("exception_type") if isinstance(failure, dict) else None
        return 0, name if isinstance(name, str) and name in ERRORS else "OtherError"
    rewards = (result.get("verifier_result") or {}).get("rewards") or {}
    reward = rewards.get("reward")
    if type(reward) in (int, float) and reward in (0, 1):
        return int(reward), None
    return None, None


def summarize(result: dict, task: str, *, held_out: bool, require_outcome: bool = True) -> dict:
    """Read the trial's result.json, never its log, agent output or exception message."""
    if result.get("task_name") not in (task, "terminal-bench/" + task):
        raise ValueError("unexpected task")
    reward, error = outcome(result)
    if require_outcome and reward is None:
        raise ValueError("missing reward or error")
    duration = None
    if result.get("started_at") and result.get("finished_at"):
        duration = (datetime.fromisoformat(result["finished_at"])
                    - datetime.fromisoformat(result["started_at"])).total_seconds()
        if duration < 0:
            raise ValueError("invalid timing")

    agent = result.get("agent_result") or {}
    spend = job_spend([agent])
    row = {
        "task": task, "reward": reward, "error_type": error, "seconds": duration,
        "tokens": {key: count(agent.get(key)) for key in ("n_input_tokens", "n_cache_tokens", "n_output_tokens")},
        "cost": {key: spend[key] for key in ("total_usd", "known_usd", "unpriced_calls", "invalid_trials")},
    }
    if not held_out:
        row["compactions"] = count((agent.get("metadata") or {}).get("wippen_compactions"))
    return row
