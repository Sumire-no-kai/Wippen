"""Compare command operands, read drift and snapshots in synthetic POSIX worktrees."""

import json
import os
from pathlib import Path
import shlex
from statistics import median
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import perf_counter

from bench.writer_isolation import digest, git
from wippen.core.file_checkpoints import shell_change_candidates

CASES = {
    "redirect": "printf changed > a.txt",
    "quoted": "printf new > 'report name.txt'",
    "append": "printf more >> b.txt",
    "unchanged": "printf clean > same.txt",
    "format": '"$PY" -I format.py a.txt same.txt',
    "glob": '"$PY" -I format.py *.txt',
    "generate": '"$PY" -I generate.py a.txt',
    "unrelated": "printf changed > a.txt",
}
READS = ("a.txt", "same.txt", "other.txt")
FORMAT = """\
from pathlib import Path
import sys
for arg in sys.argv[1:]:
    path = Path(arg)
    path.write_bytes(path.read_bytes().rstrip())
"""
GENERATE = """\
from pathlib import Path
import sys
data = Path(sys.argv[1]).read_bytes()
Path("build").mkdir()
Path("build/cache.bin").write_bytes(data)
Path("summary.md").write_text(str(len(data)), encoding="utf-8")
"""


def fixture(parent, background):
    parent.mkdir()
    git(parent, "init", "-q")
    for name, text in {"a.txt": "a   ", "b.txt": "b   ", "same.txt": "clean", "other.txt": "old",
                       "format.py": FORMAT, "generate.py": GENERATE, ".gitignore": "build/\n"}.items():
        (parent / name).write_text(text, encoding="utf-8")
    (parent / "background").mkdir()
    for i in range(background):
        (parent / "background" / str(i)).write_bytes(b"x" * 4096)
    git(parent, "add", ".")
    git(parent, "commit", "-qm", "Fixture")


def predict(command):
    """Literal redirect destinations and explicit text operands, before expansion."""
    words = shlex.split(command)
    return {word for index, word in enumerate(words) if index and (
        words[index - 1] in {">", ">>"} or word.endswith(".txt") and "*" not in word
    )}


def snapshot(root):
    start = perf_counter()
    files = {path.relative_to(root).as_posix(): digest(path.read_bytes()) for path in root.rglob("*")
             if path.name != ".git" and not path.is_symlink() and path.is_file()}
    return files, (perf_counter() - start) * 1_000


def observed_drift(before, after):
    """Simulate reads of the same three tracked files on either side of the command."""
    def reads(files):
        return [("tool.finished", dict(call_id="read", file_version=dict(path=name, sha256=files[name])))
                for name in READS]

    events = [
        ("session.started", {"task": "Run the command."}),
        *reads(before),
        ("tool.started", dict(name="run_command", call_id="shell")),
        ("tool.finished", dict(call_id="shell", status="completed", is_error=False)),
        *reads(after),
    ]
    records = (dict(sequence=i, event=event, data=data) for i, (event, data) in enumerate(events, 1))
    return shell_change_candidates(records)[1]


def trial(parent, case):
    root = parent.parent / case
    git(parent, "worktree", "add", "--detach", str(root), "HEAD")
    command = CASES[case]
    operands = predict(command)
    before, first = snapshot(root)
    subprocess.run(["/bin/sh", "-c", command], cwd=root, check=True, env={"PY": sys.executable})
    # The fixtures start clean. Include untracked files, even ignored build output.
    changed = set(git(root, "diff", "--name-only", "HEAD").splitlines())
    changed.update(git(root, "ls-files", "--others").splitlines())
    if case == "unrelated":
        (root / "other.txt").write_bytes(b"outside writer")
    after, second = snapshot(root)
    drift = observed_drift(before, after)
    snapshots = {name for name in before.keys() | after.keys() if before.get(name) != after.get(name)}
    candidates = dict(operands=operands, drift=drift, snapshots=snapshots)
    return dict(case=case, changed=sorted(changed), snapshot_ms=round(first + second, 3),
                checks={method: dict(missed=sorted(changed - paths), false=sorted(paths - changed))
                        for method, paths in candidates.items()})


def measure(background):
    with TemporaryDirectory() as directory:
        parent = Path(directory).resolve() / "parent"
        fixture(parent, background)
        rows = [trial(parent, case) for case in CASES]
        return dict(background=background, median_snapshot_ms=round(median(row["snapshot_ms"] for row in rows), 3),
                    cases=rows)


if __name__ == "__main__":
    if os.name != "posix":
        sys.exit("This fixture uses /bin/sh and Git.")
    for count in (100, 1_000):
        print(json.dumps(measure(count)))
