# M3 security acceptance

M3's operating-system sandbox targets macOS, Linux and WSL. Native Windows uses approval-only PowerShell and is outside the sandbox acceptance requirement. Its x64 and Arm CI jobs still run the portable policy, audit and replay tests. See the [Windows decision](plan.md#decision-record) and the [stage 3 review gate](stage-3-sandbox-design.md#m3-acceptance).

The fixtures use disposable workspaces, a temporary home, generated credentials, local HTTP listeners and fake provider responses. They require neither production credentials nor paid model calls.

| Requirement | Executable evidence | Qualification |
| --- | --- | --- |
| Directory grants hold at every entry point | [The child execution tests](../tests/test_child_execution.py) exercise ordinary workspace writes, a read-only directory and private scratch through the file registry, the shell and an actual write-capable child. [The backend tests](../tests/test_offline_shell.py) also cover a read-only ancestor containing the primary directory. | [Directory and child acceptance PR](https://github.com/Sumire-no-kai/Wippen/pull/245) · [macOS and Linux run](https://github.com/Sumire-no-kai/Wippen/actions/runs/47517657368) |
| Approved destinations only | [Managed shell fixtures](../tests/test_managed_shell.py) use an allowed local origin, an unlisted local/private origin, denial of direct access and concurrent invocations with separate grants. Production sibling children run offline even when the parent has a grant. | [macOS and Linux run](https://github.com/Sumire-no-kai/Wippen/actions/runs/47517657368) |
| Security decisions remain visible after resume | The managed-shell M3 fixture records a real read-only path refusal and denied broker destination, a user denial, and an unavailable launch. It compacts, reopens the log, verifies the audit entries, and confirms a new outbound attempt still needs human approval. [The REPL fixture](../tests/test_repl_features.py) exercises /audit after resume, and [provenance tests](../tests/test_provenance.py) cover old logs and child handoff. | [Audit qualification](https://github.com/Sumire-no-kai/Wippen/actions/runs/47517412399) · [Provenance qualification](https://github.com/Sumire-no-kai/Wippen/actions/runs/47518795539). Use this PR's native check for the combined M3 fixture. |
| OS enforcement applies after approval | [The native offline shell suite](../tests/test_offline_shell.py) exercises outside writes, protected Git hooks and configuration, .wippen and a synthetic .ssh key, compares approved and direct network access with the managed-shell suite, and checks that sudo cannot start a harmless command when installed. | [Native shell qualification](https://github.com/Sumire-no-kai/Wippen/actions/runs/47518473205). Use this PR's native check for the added .ssh and sudo probes. |
| Plainly written destructive commands need a human | [The command approval tests](../tests/test_destructive_commands.py) cover forced rm, hard Git reset, forced Git clean and push, and PowerShell Remove-Item -Force. Spy handlers establish that automatic and remembered approval do not run matched commands. The lexical check complements OS enforcement and is limited to plainly parsed command text. | [Command approval PR](https://github.com/Sumire-no-kai/Wippen/pull/252) |
| Pre-tool decisions cannot widen approval | [The hook tests](https://github.com/Sumire-no-kai/Wippen/blob/03b2854/tests/test_hooks.py) and the native hook cases in the shell suite cover the veto, continued ordinary approval, offline process scope and timeout. | [Hooks PR](https://github.com/Sumire-no-kai/Wippen/pull/241) · [macOS and Linux run](https://github.com/Sumire-no-kai/Wippen/actions/runs/47517618754) |

Run the native fixtures on a host with a working sandbox:

    WIPPEN_TEST_SANDBOX=1 python -m unittest discover -s tests -p test_offline_shell.py -v
    WIPPEN_TEST_SANDBOX=1 python -m unittest discover -s tests -p test_managed_shell.py -v
    WIPPEN_TEST_SANDBOX=1 python -m unittest discover -s tests -p test_child_execution.py -k test_native -v
    python -m unittest discover -s tests -p test_destructive_commands.py -v
