# Offline shell qualification

The starting point was master `3adad61`. The config switch is `offline_shell` in the user config. It defaults to false. File edit grants still use the canonical path. Other tool grants include the canonical arguments. An unavailable resource retains its existing paired tool error and produces no approval record.

## macOS

Local measurements on 2026-12-03 used Apple Silicon, macOS 27.2.1 build 26B131 and the system Seatbelt launcher. Run the real OS tests with `WIPPEN_TEST_SANDBOX=1 python -m unittest discover -s tests -p test_offline_shell.py -v`. These tests use disposable repositories, directories and loopback listeners.

- A program installed in the fixture home ran. File creation in the working directory and private temporary directory succeeded. The temporary directory disappeared after the call. A write to a sibling failed.
- A read-only reference directory containing the working directory left the project writable. A nested read-only directory refused a write. A direct read of the physical credential behind a symlinked configuration directory failed. An environment template remained readable.
- An unrestricted connection reached a live loopback listener. The same connection failed inside confinement.
- Git staged and committed in regular and linked checkouts. The linked case explicitly granted write access to the external Git administrative tree. Hooks, config and the previously absent config.worktree refused writes. The suite also retains the independent regression that the file tools refuse all writes inside .git.
- A timed-out command and an ordinary background child with redirected output left no late write. These fixtures qualify process-group cleanup. They do not establish lifecycle guarantees for every native process creation API.

The native credential-store check on the disposable macOS runner passed on 2026-12-03. It saved a unique synthetic item in a temporary Keychain. The same Python keyring reader, given the same service and account, retrieved the fixture outside Seatbelt and reported `KeyringError` inside it. The fixture permitted access without prompting. The run used no provider credentials. [Job and output](https://github.com/Sumire-no-kai/Wippen/actions/runs/47041409559/job/144030377332)

## Linux

The first hosted check ran the distribution bubblewrap package as the ordinary runner user on ubuntu-latest, with all namespaces unshared, the host mounted read-only, fresh /proc and /dev, and /bin/true as the payload. It exited successfully. [Hosted run](https://github.com/Sumire-no-kai/Wippen/actions/runs/47040460793)

Selecting the production offline shell on Linux currently fails closed. A read-only bind covers an existing file or directory. A writable Git administration directory also needs protection for names that can be absent, including config.worktree. The read-only mount probe qualifies namespace availability only. The Linux write-policy integration remains open in [#175](https://github.com/Sumire-no-kai/Wippen/issues/175). [Bubblewrap documentation](https://github.com/containers/bubblewrap/blob/main/README.md#sandboxing)

### Proposed experiment for Linux · awaiting review

Keep bubblewrap as the only additional system package. The test case is a repository where `config.worktree` does not exist, and a user who has already staged some changes. Mounting the whole Git directory read-only prevents Git from creating `index.lock` and renaming it over the index. Mounting only the real index writable also prevents that replacement. Creating a mount target in the real repository would make a previously absent file visible to the user's other Git processes. Git documents the locking protocol and which paths belong to a worktree or its common directory. [Lockfile protocol](https://git-scm.com/docs/api-lockfile) · [Repository layout](https://git-scm.com/docs/gitrepository-layout)

**Candidate for a disposable Ubuntu experiment.** Give the sandbox a private copy of the writable checkout and its permitted Git administration directories at their normal paths. Keep the host originals read-only from the process. Start with ordinary private copies so the experiment requires neither OverlayFS support nor a new system package. Include staged, unstaged and untracked content. Build the view from the approved Workspace and exclude credential contents. Keep existing readable controls read-only. For a known missing Git control, put its read-only mount target only in the private copy. In particular, an empty private `config.worktree` can be visible inside even though it stays absent on the host. An empty hooks directory is the analogous directory case. Git can then perform its normal lock and rename sequence on the private index. The linked-checkout test needs to preserve both the checkout-specific index and the shared object/ref relationships.

**Where the experiment can fail.** A fixed set of mounts cannot by itself prove the name policy for newly created directories. Verify the in-command error for protected names, including nested state and credentials. Discarding a prohibited change after the command exits does not satisfy that requirement. Compare Git's behavior with an absent versus an empty configuration on both checkout types. A private copy also delays visibility to the IDE and has a cost proportional to the copied data. These are open compatibility questions.

**Publication is a separate gate.** First demonstrate the private view without publishing anything. A production implementation would need to validate each allowed change against the original Workspace, including both sides of renames and link targets, then reconcile with the host under Git's locks and expected old refs. It must preserve pre-existing staging, concurrent IDE edits and partially completed commands. An interrupted publication needs a defined recovery path. Never replace a working checkout or its Git directory wholesale. Measure setup and publication separately before choosing this approach. If these requirements cannot be met, keep enforcement unavailable and return the trade-offs for a new decision.

The simpler alternative is a read-only Git directory and a separate trusted, narrowly scoped stage/commit operation. This would change the approved interface because scripts invoking stock `git add` and `git commit` inside the general shell would lose that capability. It requires a separate product decision. Neither option is enabled by this draft.

## Reading order

Start with the directory and Git grants in [Workspace](../wippen/tools/workspace.py). Follow their translation in the [offline launcher](../wippen/safety/offline_shell.py), then the output, timeout and process ownership logic in the [shell tool](../wippen/tools/shell_tool.py). The [qualification fixtures](../tests/test_offline_shell.py) use the shell tool's normal entry point.
