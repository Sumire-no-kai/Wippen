"""Compare two and six child slots at fixed depth with the same task and provider.

The default prints the proposed commands. Run with --execute only after
the provider, prompt and budget have been approved for paid calls.
"""

import argparse
from datetime import datetime
from decimal import Decimal
import json
import os
from pathlib import Path
import shlex
from statistics import median
import subprocess
import sys
from time import monotonic


def log_metrics(directory):
    spans = []
    retries = 0
    for path in directory.glob("*.jsonl"):
        rows = [json.loads(line) for line in path.read_text().splitlines()]
        if not rows:
            continue
        first = rows[0]
        if "parent_session_id" in first["data"]:
            began = datetime.fromisoformat(first["time"])
            finished = next((row for row in reversed(rows) if row["event"] == "session.finished"), None)
            ended = datetime.fromisoformat(finished["time"]) if finished is not None else None
            if ended is None or ended > began:
                spans.append((began, 1))
                if ended is not None:
                    spans.append((ended, -1))
        retries += sum(
            row["event"] in ("model.retry", "context.retry") and row["data"].get("error_class") == "rate_limit"
            and not row["data"].get("interrupted")
            for row in rows
        )
    active = peak = 0
    for _, change in sorted(spans):
        active += change
        peak = max(peak, active)
    return {"peak_logged_descendants": peak, "rate_limit_retries": retries, "unfinished_child_logs": active}


def measure(command, directory):
    directory.mkdir()
    stdout = directory / "stdout.json"
    stderr = directory / "stderr.log"
    start = monotonic()
    with stdout.open("w") as output, stderr.open("w") as errors:
        with subprocess.Popen(command, stdout=output, stderr=errors) as process:
            try:
                _, status, usage = os.wait4(process.pid, 0)
            except KeyboardInterrupt:
                process.terminate()
                raise
            process.returncode = os.waitstatus_to_exitcode(status)
    elapsed = monotonic() - start
    if process.returncode:
        raise SystemExit(f"Wippen exited with {process.returncode}. See {stderr}.")
    result = json.loads(stdout.read_text())
    memory = usage.ru_maxrss if sys.platform == "darwin" else usage.ru_maxrss * 1024
    return {"elapsed_seconds": elapsed, "peak_memory_bytes": memory, "tokens": result["tokens"],
            "cost": result.get("cost"), **log_metrics(directory / "sessions")}


def summarize(measurements):
    result = {}
    for slots in (2, 6):
        runs = [row for row in measurements if row["slots"] == slots]
        medians = {
            field: median(row[field] for row in runs)
            for field in ("elapsed_seconds", "peak_memory_bytes", "peak_logged_descendants", "tokens",
                          "rate_limit_retries", "unfinished_child_logs")
        }
        costs = [(row["cost"] or {}).get("total_usd") for row in runs]
        medians["total_usd"] = str(median(Decimal(cost) for cost in costs)) if all(cost is not None for cost in costs) else None
        result[str(slots)] = medians
    return {"runs": measurements, "median_by_slots": result}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workdir", type=Path, required=True)
    parser.add_argument("--task-file", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True, help="New directory for the comparison and logs")
    parser.add_argument("--runs", type=int, default=3, help="Number of runs per setting (default: 3)")
    parser.add_argument("--execute", action="store_true", help="Run the comparison, which can incur API charges")
    parser.add_argument("wippen_args", nargs=argparse.REMAINDER, help="Provider and budget options after --")
    args = parser.parse_args()
    if args.runs < 1:
        parser.error("--runs must be positive.")
    if args.execute and sys.platform not in ("darwin", "linux"):
        parser.error("Measurement requires a macOS or Linux host.")
    extras = args.wippen_args[1:] if args.wippen_args[:1] == ["--"] else args.wippen_args
    controlled = ("--workdir", "--log-dir", "--child-depth", "--child-concurrency")
    if any(option.split("=", 1)[0] in controlled for option in extras):
        parser.error("The script sets the workdir, logs, depth and concurrency.")
    task = args.task_file.read_text()
    root = args.output.resolve()
    if args.execute:
        root.mkdir()
    measurements = []
    for trial in range(1, args.runs + 1):
        for slots in (2, 6):
            directory = root / f"run-{trial:02d}-slots-{slots}"
            command = [
                sys.executable, "-m", "wippen", *extras, "--workdir", str(args.workdir.resolve()),
                "--log-dir", str(directory / "sessions"), "--child-depth", "2", "--child-concurrency", str(slots), "--", task,
            ]
            if args.execute:
                measurements.append({"run": trial, "slots": slots, "depth": 2, **measure(command, directory)})
            else:
                print(shlex.join(command))
    if args.execute:
        summary = json.dumps(summarize(measurements), indent=2) + "\n"
        (root / "comparison.json").write_text(summary)
        print(summary, end="")


if __name__ == "__main__":
    main()
