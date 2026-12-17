"""Compare scripted serial appends with two disposable detached checkouts."""

from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from time import perf_counter, sleep

from wippen.core.tool_registry import ToolError
from wippen.tools.child_limits import ChildTree
from wippen.tools.file_tools import FileTools, read_snapshot, replace_file_bytes
from wippen.tools.workspace import ReadError, Workspace

CASES = ("independent", "conflict", "dirty", "checkout", "interrupt")
BASE = b"base\n"
DELAY = 0.08


def git(repo, *args):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0",
               GIT_AUTHOR_DATE="2020-01-01T00:00:00Z", GIT_COMMITTER_DATE="2020-01-01T00:00:00Z")
    return subprocess.run(["git", "-c", "core.hooksPath=" + str(repo.parent / "empty-hooks"),
                           "-c", "core.autocrlf=false", "-c", "user.name=Fixture",
                           "-c", "user.email=fixture@example.invalid", *args], cwd=repo,
                          env=env, check=True, capture_output=True).stdout.strip().decode()


def digest(data):
    return sha256(data).hexdigest()


def disk(root):
    return sum(path.stat().st_size for path in root.rglob("*") if path.is_file())


def write(root, name, expected, new):
    workspace = Workspace(root)
    path = FileTools(workspace).write_target(name)
    previous = path.lstat()
    if read_snapshot(path, previous) != expected:
        raise RuntimeError("Stale preimage")
    replace_file_bytes(workspace, path, new, previous)


def check_scope(root, forbidden):
    tools = FileTools(Workspace(root))
    for target in (root / ".git", *forbidden):
        try:
            tools.write_target(str(target), allow_missing=True)
        except (ReadError, ToolError):
            continue
        raise AssertionError("Writer escaped its checkout")


def trial(case, isolated, delay=DELAY):
    with TemporaryDirectory() as tmp:
        root = Path(tmp).resolve()
        parent = root / "parent"
        parent.mkdir()
        git(parent, "init", "-q")
        files = ("a", "b")
        for name in files:
            (parent / name).write_bytes(BASE)
        git(parent, "add", ".")
        git(parent, "commit", "-qm", "Fixture")
        base = git(parent, "rev-parse", "HEAD")
        if case == "dirty":
            (parent / "a").write_bytes(BASE + b"staged\n")
            git(parent, "add", "a")
            (parent / "a").write_bytes(BASE + b"staged\nunstaged\n")
            (parent / "local").write_bytes(b"untracked\n")
        index = git(parent, "write-tree")
        original = {p.name: p.read_bytes() for p in parent.iterdir() if p.is_file()}
        expected = original.copy()
        edits = [("a", b"first\n"), ("a" if case == "conflict" else "b", b"second\n")]
        tree = ChildTree(max_depth=1, max_concurrent=2)
        stops = []
        journal = root / "integration.jsonl"

        def record(event, **data):
            with journal.open("a", encoding="utf-8") as out:
                print(json.dumps(dict(event=event, **data)), file=out, flush=True)
                os.fsync(out.fileno())

        def snapshot():
            return {name: digest((parent / name).read_bytes()) for name in original}

        def pause(reason):
            stops.append(dict(reason=reason, ms=elapsed(), parent=snapshot()))

        def elapsed():
            return round((perf_counter() - start) * 1000, 2)

        def writer(i):
            checkout = roots[i]
            name, line = edits[i]
            before = (checkout / name).read_bytes()
            sleep(delay)
            if isolated:
                write(checkout, name, before, before + line)
            else:
                with tree.write(lambda: False):
                    write(checkout, name, before, before + line)
            return digest((checkout / name).read_bytes())

        initial_size = disk(root)
        start = perf_counter()
        roots = [parent, parent]
        if isolated:
            roots = [root / "first", root / "second"]
            record("base", commit=base)
            for i, checkout in enumerate(roots):
                if case == "checkout" and i == 1:
                    occupied = root / "occupied"
                    occupied.write_bytes(b"keep")
                    try:
                        git(parent, "worktree", "add", "--detach", str(occupied), base)
                    except subprocess.CalledProcessError:
                        assert occupied.read_bytes() == b"keep"
                        pause("checkout refused, choose a free path before dispatch")
                    else:
                        raise AssertionError("Checkout replaced an existing file")
                git(parent, "worktree", "add", "--detach", str(checkout), base)
                admin = Path(git(checkout, "rev-parse", "--absolute-git-dir"))
                check_scope(checkout, (parent / "a", parent / ".git/config", admin / "HEAD"))
            for i in range(2):
                check_scope(roots[i], (roots[1-i] / "b",))
            with ThreadPoolExecutor(max_workers=2) as pool:
                children = list(pool.map(writer, range(2)))
            assert snapshot() == {k: digest(v) for k, v in original.items()}
        else:
            children = []


        def apply(i):
            name, line = edits[i]
            before = expected[name]
            if isolated:
                proposed = (roots[i] / name).read_bytes()
                assert proposed == BASE + line and digest(proposed) == children[i]
                if before != BASE:
                    pause("base diverged, inspect and explicitly reapply the append")
                # Script the parent's resolution only for these known append fixtures.
                with tree.write(lambda: False):
                    assert (parent / name).read_bytes() == before
                    record("preimage", path=name, previous=before.hex(), proposal=children[i])
                    write(parent, name, before, before + line)
            else:
                record("preimage", path=name, previous=before.hex())
                children.append(writer(i))
            expected[name] += line
            assert (parent / name).read_bytes() == expected[name]
            record("applied", path=name, after=digest(expected[name]))
        try:
            apply(0)
            if case == "interrupt":
                raise InterruptedError("Scripted interruption at a committed file boundary")
            apply(1)
        except InterruptedError:
            if case != "interrupt":
                raise
            pause("after first write, reconcile before continuing")
            rows = [json.loads(row) for row in journal.read_text().splitlines()]
            applied = [row for row in rows if row["event"] == "applied"]
            assert len(applied) == 1 and applied[0]["after"] == snapshot()["a"]
            expected = original.copy()
            expected["a"] += edits[0][1]
            assert snapshot() == {k: digest(v) for k, v in expected.items()}
            apply(len(applied))
        ms = elapsed()
        assert git(parent, "write-tree") == index and git(parent, "rev-parse", "HEAD") == base
        assert snapshot() == {k: digest(v) for k, v in expected.items()}
        return dict(case=case, isolated=isolated, base=base, ms=ms, extra_bytes=disk(root) - initial_size,
                    original={k: digest(v) for k, v in original.items()}, proposals=children,
                    final=snapshot(), stops=stops)


if __name__ == "__main__":
    for scenario in CASES:
        for mode in (False, True):
            print(json.dumps(trial(scenario, mode)))
