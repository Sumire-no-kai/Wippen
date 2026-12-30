"""Start one Harbor run with private results and traversable verifier staging."""

from collections.abc import Mapping, Sequence
from contextlib import nullcontext
import os
from pathlib import Path
import subprocess
import sys


def start_run(output: Path, arguments: Sequence[str], *, harbor: str = "harbor",
              env: Mapping[str, str] | None = None, quiet: bool = False,
              pass_fds: tuple[int, ...] = ()) -> subprocess.Popen:
    """Create a fresh, owner-only output tree. Only Harbor inherits mask 022."""
    if any(arg.split("=", 1)[0] == "--jobs-dir" for arg in arguments):
        raise ValueError("The launcher supplies --jobs-dir inside the private output directory.")
    output = output.absolute()
    output.mkdir(mode=0o700)
    jobs = output / "jobs"
    jobs.mkdir(mode=0o700)
    # Harbor reconstructs directory modes when transferring nested sources
    # to a separate verifier user. A supervisor's 077 would block traversal.
    # Even startup errors may quote a task. The comparison runs one trial in
    # its own session and passes the lock through to Harbor until it exits.
    destination = nullcontext(subprocess.DEVNULL) if quiet else open(
        output / "harbor.log", "xb", opener=lambda path, flags: os.open(path, flags, 0o600)
    )
    with destination as log:
        try:
            return subprocess.Popen(
                [harbor, "run", "--jobs-dir", str(jobs), *arguments], env=env,
                stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, umask=0o022,
                pass_fds=pass_fds, start_new_session=quiet,
            )
        except OSError:
            # A failed exec leaves the comparison slot reusable. Only undo
            # our empty directories. Never remove a job or a launch log.
            if quiet:
                jobs.rmdir()
                output.rmdir()
            raise


if __name__ == "__main__":
    if len(sys.argv) < 3:
        raise SystemExit("Usage: python -m bench.harbor.launch OUTPUT_DIR [harbor run arguments]")
    raise SystemExit(start_run(Path(sys.argv[1]), sys.argv[2:]).wait())
