"""Run the frozen comparison one complete Harbor trial at a time on Linux."""

import argparse
from decimal import Decimal, InvalidOperation
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
from tempfile import NamedTemporaryFile
from uuid import UUID, uuid4

from .comparison import COHORTS, MODELS, SAMPLES, summarize, tasks
from .launch import start_run
from .wiring import HARBOR_VERSION, install_requirement

ROOT = Path(__file__).resolve().parents[2]
DATASET = "terminal-bench/terminal-bench"
TAG = DATASET + "@4.1.0"
RAM = Path("/dev/shm")


class Paused(Exception):
    """Only constant, public reasons reach the terminal."""


def money(value: str) -> Decimal:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", value):
        raise ValueError("expected nonnegative USD")
    return Decimal(value)


def public_environment() -> dict:
    return {k: v for k, v in os.environ.items() if k not in MODELS.values()} | {
        "HARBOR_TELEMETRY": "0", "PYTHONPATH": str(ROOT),
    }


def inspect(*cmd: str) -> str:
    return subprocess.check_output(cmd, env=public_environment(), cwd=ROOT,
                                   stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL, text=True).strip()


def checkout() -> str:
    if inspect("git", "status", "--porcelain", "--", "wippen", "bench/harbor"):
        raise Paused("Commit or remove local changes to the runner and package first.")
    return inspect("git", "rev-parse", "HEAD")


def freeze(version: str, model: str) -> dict:
    install_requirement(version, None)
    if inspect("harbor", "--version") != HARBOR_VERSION:
        raise Paused("Unexpected Harbor version.")
    dataset = json.loads(inspect("harbor", "version", "show", TAG, "--json"))
    digest = dataset["content_hash"]
    if dataset["package"] != DATASET or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
        raise Paused("Unexpected dataset identity.")
    return dict(wippen_version=version, checkout=checkout(), harbor=HARBOR_VERSION, dataset=TAG,
                dataset_id=str(UUID(dataset["id"])), digest=digest, model=model, effort="max")


def arguments(pin: dict, task: str) -> list[str]:
    key = MODELS[pin["model"]]
    # Dispatch by immutable content, even if the registry tag moves mid-run.
    return [
        "-d", DATASET + "@" + pin["digest"], "--env", "docker",
        "-a", "bench.harbor.agent:WippenAgent", "--ak", "wippen_version=" + pin["wippen_version"],
        "-m", pin["model"], "--effort", pin["effort"], "--ae", key + "=$" + "{" + key + "}",
        "-i", "terminal-bench/" + task, "-k", "1", "-n", "1", "--job-name", "sample",
    ]


def save(path: Path, state: dict) -> None:
    # A transaction includes the charge and the corresponding trial. A
    # previous snapshot is never replaced by half a JSON document.
    with NamedTemporaryFile("w", dir=path.parent, delete=False) as stream:
        json.dump(state, stream, indent=2, allow_nan=False)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(stream.name, path)


def schedule(part: str):
    return tasks(part) * SAMPLES


def spent(state: dict) -> Decimal:
    amount = Decimal()
    for part in COHORTS:
        plan = schedule(part)
        for index, row in enumerate(state[part]):
            if plan[index] != row["task"]:
                raise Paused("Trial order changed.")
            total = row["cost"]["total_usd"]
            if total is None:
                raise Paused("An unpriced trial requires reconciliation.")
            amount += money(total)
    return amount


def settle(path: Path, state: dict, scratch: Path) -> None:
    """Import exactly once, even after the supervisor died before the checkpoint."""
    part = state["pending"]
    task = schedule(part)[len(state[part])]
    files = list((scratch / "jobs" / "sample").glob("*/result.json"))
    if len(files) != 1:
        raise Paused("Pending trial has no unique result. Check its charge before continuing.")
    row = summarize(json.loads(files[0].read_bytes()), task, held_out=part == "held-out")
    state[part].append(row)
    state["pending"] = None
    save(path, state)
    shutil.rmtree(scratch)


def run(output: Path, part: str, version: str, model: str, limit: Decimal,
        *, stdin_key: bool = False, stop=lambda: False) -> None:
    import fcntl

    output.mkdir(mode=0o700, exist_ok=True)
    if output.is_symlink() or output.stat().st_mode & 0o077:
        raise Paused("Use a private output directory.")
    path = output / "comparison.json"
    with (output / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        pin = freeze(version, model)
        if path.exists():
            state = json.loads(path.read_bytes())
            if state["pin"] != pin:
                raise Paused("Comparison identity changed.")
        else:
            state = dict(pin=pin, scratch=uuid4().hex, pending=None, **{name: [] for name in COHORTS})
            save(path, state)
        scratch = RAM / ("wippen-" + UUID(state["scratch"]).hex)
        if state["pending"] is not None:
            settle(path, state, scratch)
        elif scratch.exists():
            # Crash after save, before removal. The results are already safe.
            shutil.rmtree(scratch)

        if part == "regular" and len(state["held-out"]) != len(schedule("held-out")):
            raise Paused("Finish the held-out part first.")
        key = MODELS[model]
        secret = None
        while True:
            total = spent(state)
            remaining = schedule(part)[len(state[part]):]
            if not remaining or stop():
                return
            if total >= limit:
                raise Paused("Spending limit reached.")
            if checkout() != pin["checkout"] or inspect("harbor", "--version") != HARBOR_VERSION:
                raise Paused("Host changed during comparison.")
            if secret is None:
                if stdin_key and sys.stdin.isatty():
                    raise Paused("Use a pipe for standard input.")
                secret = (sys.stdin.readline() if stdin_key else os.environ.get(key, "")).strip()
                if not secret:
                    raise Paused("Missing provider key.")
            state["pending"] = part
            save(path, state)
            # Harbor itself writes raw agent and verifier artifacts. Keep
            # them only in private volatile staging, never in the output.
            try:
                process = start_run(scratch, arguments(pin, remaining[0]),
                                    env=public_environment() | {key: secret},
                                    quiet=True, pass_fds=(lock.fileno(),))
            except OSError:
                # No child started. Once Popen returns, only a result can
                # clear pending, even if waiting or importing fails.
                state["pending"] = None
                save(path, state)
                raise
            code = process.wait()
            settle(path, state, scratch)
            if code:
                raise Paused("Harbor exited unsuccessfully after saving a trial.")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--part", choices=COHORTS, required=True)
    parser.add_argument("--wippen-version", required=True)
    parser.add_argument("--model", choices=MODELS, required=True)
    parser.add_argument("--limit", type=money, required=True, help="Cumulative USD across both parts")
    parser.add_argument("--stdin-key", action="store_true")
    args = parser.parse_args()
    if not sys.platform.startswith("linux") or not RAM.is_dir():
        parser.error("Run on Linux with private volatile staging available under /dev/shm.")
    stopping = False

    def stop_after_trial(*_):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGINT, stop_after_trial)
    signal.signal(signal.SIGTERM, stop_after_trial)
    try:
        run(args.output, args.part, args.wippen_version, args.model, args.limit,
            stdin_key=args.stdin_key, stop=lambda: stopping)
    except Paused as exc:
        print(exc, file=sys.stderr)
        return 2
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError, IndexError,
            AttributeError, InvalidOperation, OverflowError):
        # Never echo a task, path, command, exception message or provider response.
        print("Comparison paused. Check installation, pinned inputs and pending trial.", file=sys.stderr)
        return 2
    return 130 if stopping else 0


if __name__ == "__main__":
    sys.exit(main())
