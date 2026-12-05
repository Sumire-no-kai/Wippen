"""Compare two and six child slots at fixed depth with the same task and provider.

The default prints the proposed commands. Run with --execute only after
the provider, prompt and budget have been approved for paid calls.
"""

import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import shlex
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workdir", type=Path, required=True)
    parser.add_argument("--task-file", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True, help="New directory for the comparison and logs")
    parser.add_argument("--execute", action="store_true", help="Run the comparison, which can incur API charges")
    parser.add_argument("wippen_args", nargs=argparse.REMAINDER, help="Provider and budget options after --")
    args = parser.parse_args()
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
    for slots in (2, 6):
        directory = root / f"slots-{slots}"
        command = [
            sys.executable, "-m", "wippen", *extras, "--workdir", str(args.workdir.resolve()),
            "--log-dir", str(directory / "sessions"), "--child-depth", "2", "--child-concurrency", str(slots), "--", task,
        ]
        if args.execute:
            measurements.append({"slots": slots, "depth": 2, **measure(command, directory)})
        else:
            print(shlex.join(command))
    if args.execute:
        summary = json.dumps(measurements, indent=2) + "\n"
        (root / "comparison.json").write_text(summary)
        print(summary, end="")


if __name__ == "__main__":
    main()
