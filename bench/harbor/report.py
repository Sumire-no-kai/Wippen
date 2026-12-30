"""Offline Stage 5 comparison. One model, one leaderboard row and one cohort."""

import argparse
from decimal import Decimal, InvalidOperation
import json
import math
from pathlib import Path
from random import Random
import statistics

from .comparison import COHORTS, ERRORS, SAMPLES, count, outcome, summarize, tasks
from .final_run import TAG, money
from .wiring import install_requirement

# Source for row identities and request notes: runbook sections 3 and 8,
# and the 2026-12-08 comparison in issue #330. No request is replayed here.
ROWS = {
    "openai/gpt-6.2-sol": ("codex", "0.169.0", "599de402-853f-5d2a-ba01-99dd7095987f"),
    "anthropic/claude-haiku-5-5": ("claude-code", "2.1.311", "7c0a5496-b45a-56f9-bd0a-b6e13bbd4485"),
}
REQUESTS = {
    "codex": [
        "The Responses request type has no max_output_tokens. The trigger depends on model "
        "metadata and policy. The row's exact compaction threshold is unknown.",
        "Responses Lite sets reasoning.context to all_turns. The other path omits it. "
        "The actual gateway path is unknown.",
        "Wippen sets all_turns, disables server truncation and fits up to 128000 output "
        "tokens to the turn. At the 922000 input cap its 90% trigger is about 829800.",
    ],
    "claude-code": [
        "Claude Code requested 128000 output tokens and compacts near 367000 when the "
        "400000 policy applies. Wippen starts at 128000, reduces the reservation as "
        "needed and compacts near 899000 on a 1000000 window.",
        "Claude Code requested adaptive thinking with thinking.display=updates and "
        "clear_thinking_20251015 with keep=all. Wippen omits both settings.",
        "Captured betas: interleaved-thinking-2025-05-14, context-management-2025-06-27, "
        "claude-code-20250219, per-turn-control-2026-07-01, mid-conversation-tool-changes-2026-07-01, "
        "thinking-token-count-2026-05-13, advanced-tool-use-2025-11-20, effort-2025-11-24, "
        "thinking-display-updates-2026-08-18.",
    ],
}
TOKENS = ("n_input_tokens", "n_cache_tokens", "n_output_tokens")
DRAWS = 10000


def selected_results(jobs, part, model, *, row_ids=None, version=None):
    """Select trial directories before opening files. Never scan logs or job summaries."""
    seen = set()
    name, release, job = ROWS[model]
    for directory in jobs:
        if not directory.is_dir():
            raise ValueError("missing job directory")
        for task in tasks(part):
            # Harbor 0.28 TrialConfig.generate_trial_name truncates this prefix.
            prefix = task[:32].rstrip("_-")
            for path in sorted(directory.glob(prefix + "__*/result.json")):
                if path.parent.is_symlink() or path.is_symlink() or not path.is_file():
                    raise ValueError("invalid result file")
                trial = json.loads(path.read_bytes())
                identifier = trial["id"]
                if row_ids is not None and identifier not in row_ids:
                    continue
                if not identifier or identifier in seen:
                    raise ValueError("missing or duplicate trial ID")
                seen.add(identifier)
                if trial["task_name"].removeprefix("terminal-bench/") != task:
                    raise ValueError("unexpected task")
                config = trial["config"]
                agent = config["agent"]
                options = agent["kwargs"]
                if agent["model_name"] != model or options["reasoning_effort"] != "max":
                    raise ValueError("different model or effort")
                if row_ids is None:
                    if trial["agent_info"]["name"] != "wippen" or options.get("wippen_version") != version:
                        raise ValueError("different Wippen install")
                    yield summarize(trial, task, held_out=part == "held-out", require_outcome=False)
                else:
                    info = trial["agent_info"]
                    if (info["name"], info["version"]) != (name, release) or config.get("job_id") != job:
                        raise ValueError("different leaderboard row")
                    reward, error = outcome(trial)
                    context = trial.get("agent_result") or {}
                    price = context.get("cost_usd")
                    valid = type(price) in (int, float) and math.isfinite(price) and price >= 0
                    yield {"task": task, "reward": reward, "error_type": error,
                           "tokens": {key: count(context.get(key)) for key in TOKENS},
                           "cost": {"total_usd": format(Decimal(str(price)), "f") if valid else None}}


def group(rows, names):
    groups = {name: [] for name in names}
    for row in rows:
        values = groups[row["task"]]
        reward, error = row["reward"], row["error_type"]
        if error is not None:
            if error not in ERRORS | {"OtherError"}:
                raise ValueError("invalid error type")
            row = dict(row, reward=0)
        elif reward is not None and (type(reward) is not int or reward not in (0, 1)):
            raise ValueError("invalid reward")
        values.append(row)
        if len(values) > SAMPLES:
            raise ValueError("too many samples")
    return groups


def measure(values, expected):
    known = [v for v in values if v is not None]
    total = sum(known)
    complete = len(known) == expected
    return {"missing": expected - len(known), "known_sum": total if known else None,
            "mean": total / expected if complete else None}


def metrics(groups, names):
    expected = SAMPLES * len(names)
    rows = [row for name in names for row in groups[name]]
    errors = [r["error_type"] for r in rows if r["error_type"]]
    passes = measure([r["reward"] for r in rows], expected)
    perfect = sum(all(r["reward"] for r in groups[name]) for name in names)
    return {
        "observed": len(rows), "expected": expected, "missing_rewards": passes["missing"],
        "pass@1": passes["mean"], "pass^5": None if passes["missing"] else perfect / len(names),
        "errors": len(errors), "timeouts": sum("Timeout" in e for e in errors),
        "tokens": {k: measure([count(r["tokens"].get(k)) for r in rows], expected) for k in TOKENS},
        "usd": measure([money(v) if (v := r["cost"]["total_usd"]) is not None else None for r in rows],
                       expected),
    }


def differences(left, right, names, estimates):
    """Draw each task once per iteration, preserving the two fixed task lists."""
    if any(e["missing_rewards"] for e in estimates):
        return None
    rng = Random(20261230)
    wins = [[sum(r["reward"] for r in side[t]) for t in names] for side in (left, right)]
    draws = {"pass@1": [], "pass^5": []}
    for _ in range(DRAWS):
        a, b = ([rng.betavariate(k + .5, SAMPLES - k + .5) for k in side] for side in wins)
        draws["pass@1"].append((sum(a) - sum(b)) / len(names))
        draws["pass^5"].append(sum(p ** SAMPLES - q ** SAMPLES for p, q in zip(a, b)) / len(names))
    result = {}
    for key, values in draws.items():
        quantiles = statistics.quantiles(values, n=40, method="inclusive")
        result[key] = {"observed": estimates[0][key] - estimates[1][key],
                       "credible_95": [quantiles[0], quantiles[-1]]}
    return result


def compactions(rows):
    known = [r for r in rows if count(r.get("compactions")) is not None]
    result = {"unknown": len(rows) - len(known)}
    for flag, label in ((True, "compacted"), (False, "uncompacted")):
        trials = [r for r in known if bool(r["compactions"]) == flag]
        rate = measure([r["reward"] for r in trials], len(trials))["mean"] if trials else None
        result[label] = {"n": len(trials), "pass@1": rate}
    return result


def compare(part, model, version, ours, theirs):
    names = tasks(part)
    left, right = group(ours, names), group(theirs, names)
    agent, release, job = ROWS[model]

    def compare_group(subset):
        a, b = metrics(left, subset), metrics(right, subset)
        return {"wippen": a, "row": b,
                "wippen_minus_row": differences(left, right, subset, (a, b))}

    return {
        "part": part, "model": model, "wippen_version": version, "effort": "max",
        "row": {"agent": agent, "version": release, "job": job},
        "method": (
            "Observed pass@1 is mean reward. Observed pass^5 is the fraction of tasks with five successes. "
            "Missing rewards suppress both rates and their differences. Each interval uses 10000 draws, "
            "independent Jeffreys Beta(1/2,1/2) priors per task and harness, and equal-tailed 95% posterior "
            "quantiles of the mean differences in p and p^5. Conditional on fixed tasks and independent, "
            "exchangeable trials. Five samples are prior-sensitive. Intervals exclude task selection, "
            "shared failures, service drift, request differences and multiple-comparison correction."
        ),
        "request_notes": REQUESTS[agent],
        "tasks": {task: compare_group([task]) for task in names},
        "categories": {category: compare_group(group_names) for category, group_names in COHORTS[part].items()},
        "overall": compare_group(names),
        "compactions": compactions([r for t in names for r in left[t]]) if part == "regular" else None,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--part", choices=COHORTS, required=True)
    parser.add_argument("--model", choices=ROWS, required=True)
    parser.add_argument("--wippen-version", required=True)
    parser.add_argument("--row", type=Path, required=True)
    parser.add_argument("--row-ids", type=Path, required=True)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--checkpoint", type=Path)
    source.add_argument("--wippen-job", action="append", type=Path)
    args = parser.parse_args()
    part, model, version = args.part, args.model, args.wippen_version
    lost = None  # Raw jobs do not say how often a trial had to run again.
    try:
        install_requirement(version, None)
        if args.checkpoint:
            snapshot = json.loads(args.checkpoint.read_bytes())
            pin = snapshot["pin"]
            if (pin["model"], pin["effort"], pin["wippen_version"], pin["dataset"]) != (model, "max", version, TAG):
                raise ValueError("different comparison")
            # Pending slots may precede completed jobs when trials overlap.
            ours = [row for row in snapshot[part] if row is not None]
            lost = sum(attempt["part"] == part for attempt in snapshot["lost"])
        else:
            ours = selected_results(args.wippen_job, part, model, version=version)
        ids = args.row_ids.read_text(encoding="utf-8").split()
        if not ids or len(ids) != len(set(ids)):
            raise ValueError("invalid selection")
        theirs = selected_results([args.row], part, model, row_ids=set(ids))
        report = compare(part, model, version, ours, theirs) | {"wippen_lost_attempts": lost}
        print(json.dumps(report, indent=2, default=str, allow_nan=False))
    except (OSError, ValueError, TypeError, KeyError, AttributeError, InvalidOperation, OverflowError):
        parser.error("Check the cohort, pinned identities, row selection and trial records.")


if __name__ == "__main__":
    main()
