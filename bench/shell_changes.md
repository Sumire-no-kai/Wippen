# Which paths did a shell command change?

Decision rule recorded before the measurement, 2026-12-30. Consider
attributing a path to a shell command only if its method misses no
fixture change, never reports a false match (including an unrelated
writer), and adds at most 50 ms median observation time per command
with 1,000 background files. Even a perfect path list would need a
separate preimage and restore design before changing rewind.

## Method

Run `python -m bench.shell_changes` on POSIX with Git. Each case uses a
clean disposable detached worktree. Exercise overwrite, quoted output,
append, an identical rewrite, a whitespace formatter with explicit
operands and a glob, a generator and an unrelated writer. Compare
against `git diff --name-only HEAD` plus `git ls-files --others` immediately
after the command, including ignored build output. For the last case,
make an unrelated change after recording this reference and before the
second observation.

* **Operands** predict literal redirection targets and explicit `.txt`
  operands before executing the command. This deliberately simple rule
  does no wildcard expansion.
* **Read drift** uses the [production candidate counter](../wippen/core/file_checkpoints.py)
  with synthetic reads of three existing paths on both sides of each
  command, using their real SHA-256 digests.
* **Snapshots** compare SHA-256 digests of every regular fixture file
  except the Git pointer. No file contents are kept for restoration.

## Results

Measured on 2026-12-30 at 6b802f7 on an idle machine with Python 3.13 on macOS arm64.
At each size eight commands changed nine paths in total, counted per
command. Counts were identical with 100 and 1,000 background files
of 4 KiB each.

| Method | Correct paths | Missed | False matches |
|---|---:|---:|---:|
| Operands | 5 | 4 | 3 |
| Read drift | 4 | 5 | 1 |
| Snapshots | 9 | 0 | 1 |

Operands missed glob edits and generated files and counted two
unchanged outputs and a read-only input. Read drift missed new and
unread paths. Both observations counted the unrelated writer. Median
time for both snapshots together grew from 5.41 to 48.35 ms,
excluding command execution, checkout and Git verification. These tiny
clean worktrees omit renames, mode changes, links and concurrent edits
inside the reference interval.

Keep shell candidates advisory. No method passed. Snapshots stayed just
inside the time limit here, but they blame the command for another writer's
edit. **Rewind still
cannot restore shell-only changes.** Only built-in file writes have the
[checkpoint data](../docs/stage-4-checkpoints.md) for restoration.
