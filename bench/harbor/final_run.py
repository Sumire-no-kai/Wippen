"""Run the frozen comparison with private, resumable Harbor jobs on Linux."""

import argparse
from collections import deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from decimal import Decimal, InvalidOperation
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
from tempfile import NamedTemporaryFile
from uuid import UUID

from .comparison import COHORTS, MODELS, SAMPLES, summarize, tasks
from .launch import start_run
from .wiring import HARBOR_VERSION, install_requirement

ROOT = Path(__file__).resolve().parents[2]
DATASET = "terminal-bench/terminal-bench"
TAG = DATASET + "@4.1.0"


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
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def schedule(part: str):
    return tasks(part) * SAMPLES


UNPRICED = "An unpriced trial requires --reserve-unpriced or reconciliation."


def spent(state: dict, reserve: Decimal | None = None) -> Decimal:
    """Admission estimate only. Never fill a missing price in the result."""
    amount = Decimal()
    if state["lost"]:
        if reserve is None:
            raise Paused(UNPRICED)
        amount += reserve * len(state["lost"])
    for part in COHORTS:
        plan = schedule(part)
        for index, row in enumerate(state[part]):
            if row is None:  # A slot was dispatched but has not settled yet.
                continue
            if plan[index] != row["task"]:
                raise Paused("Trial order changed.")
            cost = row["cost"]
            if cost["invalid_trials"]:
                raise Paused("An inconsistent ledger requires reconciliation.")
            if cost["total_usd"] is None:
                if reserve is None:
                    raise Paused(UNPRICED)
                amount += money(cost["known_usd"]) + reserve
            else:
                amount += money(cost["total_usd"])
    return amount


def private_dir(directory: Path) -> None:
    directory.mkdir(mode=0o700, exist_ok=True)
    if directory.is_symlink() or directory.stat().st_mode & 0o077:
        raise Paused("Use a private output directory.")


def trial_dir(output: Path, part: str, index: int) -> Path:
    return output / part / f"{index + 1:04d}"


def settle(path: Path, state: dict, part: str, index: int) -> bool:
    """Only a unique result can replace the pending slot. Retain the whole job."""
    folder = trial_dir(path.parent, part, index)
    if folder.is_symlink() or not folder.is_dir() or folder.stat().st_mode & 0o077:
        return False
    job = folder / "jobs" / "sample"
    if job.parent.is_symlink() or job.is_symlink():
        return False
    files = list(job.glob("*/result.json"))
    if len(files) != 1 or files[0].parent.is_symlink() or files[0].is_symlink() or not files[0].is_file():
        return False
    task = schedule(part)[index]
    try:
        result = json.loads(files[0].read_bytes())
        row = summarize(result, task, held_out=part == "held-out")
    except (OSError, ValueError, TypeError, KeyError, AttributeError, InvalidOperation, OverflowError):
        # A torn file must not hide other completed trials on recovery.
        return False
    state[part][index] = row
    save(path, state)
    return True


def release(path: Path, state: dict, part: str, index: int) -> bool:
    """Free the slot of a trial that ended without a result. Keep its evidence."""
    folder = trial_dir(path.parent, part, index)
    if not os.path.lexists(folder):  # Created before Harbor starts, so nothing ran.
        return True
    if folder.is_symlink():
        return False
    for file in folder.glob("jobs/sample/*/result.json"):
        try:
            json.loads(file.read_bytes())
        except ValueError:  # The host stopped while Harbor wrote it.
            continue
        return False  # An outcome exists. Never replace it with another attempt.
    # Record the attempt before moving it. Stopping in between can only
    # reserve too much.
    state["lost"].append({"part": part, "slot": index + 1})
    save(path, state)
    folder.rename(folder.with_name(f"{folder.name}.lost-{len(state['lost'])}"))
    return True


MISSING = ("Pending trial has no unique usable result. Check its harbor.log and charge, "
           "then use --rerun-lost or reconcile it.")


def recover(path: Path, state: dict, rerun_lost: bool) -> None:
    # Children inherit the lock. Once this supervisor acquires it, no trial is
    # running, and only the operator can decide about one without a result.
    missing = False
    for part in COHORTS:
        if state[part]:
            private_dir(path.parent / part)
        for index, row in enumerate(state[part]):
            if row is None and not settle(path, state, part, index):
                missing |= not (rerun_lost and release(path, state, part, index))
    if missing:
        raise Paused(MISSING)


def dispatch(path, state, part, limit, reserve, concurrency, stdin_key, stop, lock):
    pin = state["pin"]
    key = MODELS[pin["model"]]
    secret = None
    plan = schedule(part)
    rows = state[part]
    # Released slots come first, then the rest of the plan in order.
    todo = deque(i for i in range(len(plan)) if i >= len(rows) or rows[i] is None)
    active = {}
    pause = None
    # Only the supervisor mutates the checkpoint. Waiters do nothing except
    # reap their own child, so slow trials never hold up faster results.
    with ThreadPoolExecutor(max_workers=concurrency) as waiters:
        while True:
            if pause is None:
                try:
                    amount = spent(state, reserve)
                except Paused as exc:
                    pause = exc
            while pause is None and len(active) < concurrency and todo and not stop():
                if amount >= limit:
                    pause = Paused("Spending limit reached.")
                    break
                if checkout() != pin["checkout"] or inspect("harbor", "--version") != HARBOR_VERSION:
                    pause = Paused("Host changed during comparison.")
                    break
                if secret is None:
                    if stdin_key and sys.stdin.isatty():
                        raise Paused("Use a pipe for standard input.")
                    secret = (sys.stdin.readline() if stdin_key else os.environ.get(key, "")).strip()
                    if not secret:
                        raise Paused("Missing provider key.")
                if stop() or any(f.done() for f in active):
                    break
                index = todo[0]
                folder = trial_dir(path.parent, part, index)
                if folder.exists() or folder.is_symlink():
                    raise Paused("Trial directory already exists. Preserve the previous evidence.")
                if index == len(rows):
                    rows.append(None)
                    save(path, state)
                try:
                    process = start_run(folder, arguments(pin, plan[index]),
                                        env=public_environment() | {key: secret},
                                        supervised=True, pass_fds=(lock.fileno(),))
                except OSError:
                    # Popen failed. No other launch failure permits a retry.
                    if index == len(rows) - 1:
                        rows.pop()
                        save(path, state)
                    raise
                todo.popleft()
                active[waiters.submit(process.wait)] = index
            if not active:
                if pause is not None:
                    raise pause
                return
            finished, _ = wait(active, return_when=FIRST_COMPLETED)
            for future in finished:
                index = active.pop(future)
                code = future.result()
                if not settle(path, state, part, index):
                    pause = Paused(MISSING)
                elif code and pause is None:
                    pause = Paused("Harbor exited unsuccessfully after saving a trial.")


def run(output: Path, part: str, version: str, model: str, limit: Decimal,
        *, stdin_key: bool = False, stop=lambda: False, concurrency: int = 1,
        reserve: Decimal | None = None, rerun_lost: bool = False) -> None:
    import fcntl

    if type(concurrency) is not int or concurrency < 1:
        raise ValueError("Concurrency must be a positive integer.")
    if reserve is not None and (not reserve.is_finite() or reserve <= 0):
        raise ValueError("The reserve must be positive.")
    if rerun_lost and reserve is None:
        raise ValueError("Rerunning a lost trial needs a reserve for its charge.")
    private_dir(output)
    path = output / "comparison.json"
    with (output / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        pin = freeze(version, model)
        if path.exists():
            state = json.loads(path.read_bytes())
            if state["pin"] != pin:
                raise Paused("Comparison identity changed.")
            if state.get("pending") is not None:
                raise Paused("Reconcile the legacy pending trial before continuing.")
            recover(path, state, rerun_lost)
        else:
            state = dict(pin=pin, lost=[], **{name: [] for name in COHORTS})
            save(path, state)
        held_out = state["held-out"]
        if part == "regular" and (None in held_out or len(held_out) != len(schedule("held-out"))):
            raise Paused("Finish the held-out part first.")
        private_dir(output / part)
        dispatch(path, state, part, limit, reserve, concurrency, stdin_key, stop, lock)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--part", choices=COHORTS, required=True)
    parser.add_argument("--wippen-version", required=True)
    parser.add_argument("--model", choices=MODELS, required=True)
    parser.add_argument("--limit", type=money, required=True, help="Cumulative USD across both parts")
    parser.add_argument("--concurrency", type=int, default=1, help="Maximum simultaneous single-trial jobs")
    parser.add_argument("--reserve-unpriced", type=money,
                        help="Extra USD per unpriced or lost trial for the spending limit only")
    parser.add_argument("--rerun-lost", action="store_true",
                        help="Run trials again that ended without a result, for example after a host restart")
    parser.add_argument("--stdin-key", action="store_true")
    args = parser.parse_args()
    if not sys.platform.startswith("linux"):
        parser.error("Run on Linux.")
    if args.concurrency < 1 or (args.reserve_unpriced is not None and args.reserve_unpriced <= 0):
        parser.error("Concurrency and the optional reserve must be positive.")
    if args.rerun_lost and args.reserve_unpriced is None:
        parser.error("--rerun-lost needs --reserve-unpriced for the charge of each lost trial.")
    stopping = False

    def stop_after_trial(*_):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGINT, stop_after_trial)
    signal.signal(signal.SIGTERM, stop_after_trial)
    try:
        run(args.output, args.part, args.wippen_version, args.model, args.limit,
            stdin_key=args.stdin_key, stop=lambda: stopping,
            concurrency=args.concurrency, reserve=args.reserve_unpriced, rerun_lost=args.rerun_lost)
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
