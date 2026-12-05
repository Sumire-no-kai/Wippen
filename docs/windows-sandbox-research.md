# Native Windows sandbox research

This report evaluates a native Windows process sandbox against Wippen's [stage 3 design](stage-3-sandbox-design.md). It is a proposal. The existing native PowerShell launcher and the WSL path retain their released behavior. [Windows decision record](plan.md#decision-record)

## Requirements

- Write only to granted workspaces and private temporary storage.
- Read broadly with explicit credential and environment-file exclusions.
- Protect Git hooks and configuration, Wippen policy and state, and a read-only nested workspace.
- Start each command offline. Admit HTTP(S) through a session broker endpoint scoped to one invocation.
- Own the complete process tree through cancellation and timeout.
- Give child agents a confined shell or omit the shell.
- Keep Git, PowerShell, Python and virtual environments, pip, Node and npm, and dotnet usable.

## Reproduce the experiment

The [hosted workflow](../.github/workflows/windows-sandbox-research.yml) runs `python -u experiments/windows-sandbox/probe.py` on Windows x64 and Arm. It creates a temporary fixture, uses a synthetic secret and a loopback listener, and compares a Job Object control against zero-capability AppContainer and LPAC. The fixture checks an AF_UNIX listener and inherited anonymous pipes, with a local echo protocol and no network forwarding. The report will record run links and results after both jobs finish. [Probe](../experiments/windows-sandbox/probe.py)
