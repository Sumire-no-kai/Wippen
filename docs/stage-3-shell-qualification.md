# Offline shell qualification

The starting point was master `3adad61`. The config switch is `offline_shell` in the user config. It defaults to false. File edit grants still use the canonical path. Other tool grants include the canonical arguments. An unavailable resource retains its existing paired tool error and produces no approval record.

## macOS

Local measurements on 2026-12-03 used Apple Silicon, macOS 27.2.1 build 26B131 and the system Seatbelt launcher. Run the real OS tests with `WIPPEN_TEST_SANDBOX=1 python -m unittest discover -s tests -p test_offline_shell.py -v`. These tests use disposable repositories, directories and loopback listeners.

- A program installed in the fixture home ran. File creation in the working directory and private temporary directory succeeded. The temporary directory disappeared after the call. A write to a sibling failed.
- A read-only reference directory containing the working directory left the project writable. A nested read-only directory refused a write. A direct read of the physical credential behind a symlinked configuration directory failed. An environment template remained readable.
- An unrestricted connection reached a live loopback listener. The same connection failed inside confinement.
- Git staged and committed in regular and linked checkouts. The linked checkout used its registered Git administration and common directories automatically. Hooks, config and the previously absent config.worktree refused writes. The suite also retains the independent regression that the file tools refuse all writes inside .git.
- A timed-out command and an ordinary background child with redirected output left no late write. These fixtures qualify process-group cleanup. A reviewer observed a descendant launched with `posix_spawn` and `setsid=True` write a workspace marker after the call returned. It remained confined.

The native credential-store check on the disposable macOS runner passed on 2026-12-03. It saved a unique synthetic item in a temporary Keychain. The same Python keyring reader, given the same service and account, retrieved the fixture outside Seatbelt and reported `KeyringError` inside it. The fixture permitted access without prompting. The run used no provider credentials. [Job and output](https://github.com/Sumire-no-kai/Wippen/actions/runs/47041409559/job/144030377332)

## Linux

The first hosted check ran the distribution bubblewrap package as the ordinary runner user on ubuntu-latest, with all namespaces unshared, the host mounted read-only, fresh /proc and /dev, and /bin/true as the payload. It exited successfully. [Hosted run](https://github.com/Sumire-no-kai/Wippen/actions/runs/47040460793)

The backend binds the live checkout. For each protected location beneath a writable grant it fixes the ancestor directories in place, mounts an existing control read-only, or leases a temporary mount target at the first missing component. Independent processes take a shared lock per target. The last lease removes the original placeholder only if its filesystem identity and timestamps are unchanged. If the harness is killed before cleanup, the next lease at that location can complete the cleanup. Mount leases are held across setup, execution and ordinary teardown.

An absent protected name can appear as an empty file in the host checkout while a command is running. The author tested Git 2.55.0 with worktree configuration enabled and observed identical configuration and status output with an empty versus an absent `config.worktree`, in both regular and linked checkouts. [Author's review](https://github.com/Sumire-no-kai/Wippen/pull/176#issuecomment-7368781895)

The Linux profile discovers existing environment files and nested Git controls in writable roots at launch. Read-only roots are excluded from this scan. A confined shell can read an env file in a read-only reference directory, while the file tools still refuse env filenames. Configured private paths and standard credential locations are masked regardless of the root grant. When a scan cannot list an owned directory, the shell masks the entire directory. It skips unlistable directories owned by another user.

Linux permits a command to initialize a nested repository under a writable root. The new Git config and hooks sit outside the launch-time snapshot. Host Git can load that config and run those hooks if used in the new repository later. macOS refuses new `.git` names outside private temporary storage. Both backends protect the common Git administration directory's entire `modules` subtree, including absent submodule directories. Use the host shell to commit or perform other writes inside a submodule. The native fixture tests that the sandbox refuses to create a directory in that subtree.

The Linux filter supports native x86-64 and AArch64 instruction sets. A host or architecture for which the backend cannot construct confinement returns a tool error.

**Ubuntu qualification on 2026-12-03.** Two overlapping real shells observed the same missing target. It survived the first exit and disappeared after the second. Git staged with `add -A` without staging a placeholder, committed in both checkout types and updated a branch called `feature/config` in the fixture with a pre-existing common-directory pointer. This earlier run exposed the missing-pointer case described below. The same Python Secret Service reader retrieved a disposable test item on the host and raised `PermissionError` in the sandbox, even when the test supplied the correct session bus address. Both delayed-write fixtures passed after the namespace reaper was kept in the process group owned by the shell tool. [Linux run](https://github.com/Sumire-no-kai/Wippen/actions/runs/47043984769/job/144039070366) · [macOS run](https://github.com/Sumire-no-kai/Wippen/actions/runs/47043984769/job/144039070093)

**Git common-directory mount target.** Host Git 2.55.0 exits 128 if an ordinary repository's `commondir` is empty. Wippen exclusively creates the host inode in the Git administration directory, writes exactly `.` and publishes it at the missing name with a no-replace hard link before starting bubblewrap. A real pointer that appears first wins. Registered linked-worktree pointers retain their contents and are bound read-only. The last lease verifies identity and exact bytes, detaches the directory entry, and checks what it actually captured before deletion. If a host update won that race, Wippen restores its pointer. If another host writer has also filled the original name, Wippen preserves both and reports the saved path. A process killed during publication or retirement can leave a temporary file in the Git administration directory.

The author compared ordinary Git operations with a missing pointer and with a self pointer in Git 2.55.0. Status, add, commit, log, stash, branches, worktree operations, gc, fsck and hook execution agreed. During the lease, `git rev-parse --git-common-dir` at the regular repository root and `git config --show-origin` for its local config display absolute paths. [Author's measurements](https://github.com/Sumire-no-kai/Wippen/pull/176#issuecomment-7369020015)

The Linux regression holds a real bubblewrap command open while the host checks status in the regular checkout and an initialized submodule, creates a commit, lists linked worktrees, and checks both forms of path output. Only the writable administration directory receives a temporary pointer because the submodule administration directory is already read-only. On exit the temporary pointer disappears and the existing linked pointer retains its inode and contents. The empty-pointer control runs independently of bubblewrap. [Regression tests](../tests/test_offline_shell.py)

## Reading order

Start with the directory and Git grants in [Workspace](../wippen/tools/workspace.py). Follow their translation in the [offline launcher](../wippen/safety/offline_shell.py), then the output, timeout and process ownership logic in the [shell tool](../wippen/tools/shell_tool.py). The [qualification fixtures](../tests/test_offline_shell.py) use the shell tool's normal entry point.
