# Native Windows sandbox research

**Proposal · 2026-12-05.** Wippen 0.1.0b2 runs natively on Windows. Its PowerShell runner asks for approval and controls process lifetime. The command still runs with the user's filesystem and network access. A reference folder that the built-in file tools treat as read-only can still be writable to that command. WSL selects the Linux backend inside the distribution. This proposal leaves the release and the decision record intact. [Release decision](plan.md#decision-record) · [Native runner](../wippen/safety/windows_shell.py) · [Shell dispatch](../wippen/tools/shell_tool.py) · [Existing qualification](stage-3-shell-qualification.md)

**Documented** identifies source or documentation, **Measured** identifies a hosted runner observation, and **Inference** identifies a design judgment. External documentation and issue status were checked on **2026-12-05**. Code references are pinned. The scope is the shell and its descendants. Host file tools, model clients and remote MCP connections have separate boundaries. [Stage 3 design](stage-3-sandbox-design.md#execution-architecture)

## Requirements

**Documented — Wippen.** A platform backend must enforce the admitted policy before model-controlled code starts. Approval gives permission for one operation within that policy. If selected confinement cannot enforce it, the command is refused. [Stage 3 design](stage-3-sandbox-design.md#filesystem-and-process-boundaries) · [Network decisions](stage-3-sandbox-design.md#b-where-network-policy-is-enforced) · [Rollout](stage-3-sandbox-design.md#rollout)

| Check | Qualification contract |
| --- | --- |
| **W** · Write ceiling | Allow only granted writable roots and private temporary storage. A read-only subtree inside a writable root stays read-only. A read-only root that contains the primary workspace leaves that workspace writable. |
| **R** · Read policy | Allow broad host reads with explicit credential and environment-file exclusions. Check aliases, user-installed runtimes and Windows Credential Manager separately. |
| **G** · Protected controls | Protect Git hooks, configuration and common administration paths, plus Wippen configuration, policy and session state. Cover absence, overlapping roots, nested repositories and linked worktrees. Allow index, objects and refs for ordinary staging and committing. |
| **N** · Network | Start offline. Permit HTTP and CONNECT only through the per-invocation broker endpoint and its temporary credential. Preserve destination and redirect checks, preapproved private endpoints, cancellation and expiry. A second local service is outside this grant. |
| **P** · Process lifetime | Own the leader and descendants before execution. Close their scope and the broker on ordinary exit, timeout or cancellation. Release the writer lease after the work has stopped. |
| **C** · Children | Supply a confined shell whose scope is an intersection of the child's request and its parent's grants, or omit the child shell. Send approvals to the primary session. |
| **T** · Tools | Exercise PowerShell, Git status/add/commit, Python with pip and venv, Node with npm and dotnet. Version checks are startup evidence. Test real offline work and approved HTTP(S) with local fixtures. |

**Documented.** The macOS backend confines the process to one permitted loopback port. The Linux backend gives the host broker a listener bound inside the isolated network namespace. Both share Wippen's transport-independent destination checks and invocation lifetime. [Existing endpoint contract](stage-3-sandbox-design.md#outbound-network)

## Existing harnesses

### Codex on Windows

**Documented.** Codex documents three distinct paths. Desktop may prefer MXC when the version and host support it. Explicit MXC selection fails when unavailable, while a preference can fall back to the configured legacy path during selection. The code references below are pinned to **3ce8141ab3590a1afb0e5845e2e1e90647f36910**. [Windows documentation][codex-docs] · [Selection code][codex-select]

| Backend | Filesystem, identity and process | Network | Setup and cleanup |
| --- | --- | --- | --- |
| **MXC** | The wrapper calls Microsoft's public MXC SDK on a compatible native PSEC host. It translates policy to read-only, writable and denied paths with protected metadata overrides. It launches suspended, keeps a kill-on-close job, and uses desktop isolation with the Win32 support PowerShell requires. | The pinned Codex adapter blocks ordinary non-loopback egress in managed mode and allows host loopback. Proxied requests are checked by Codex's broker. The adapter does not use MXC's proxy peer identity, and direct loopback traffic does not receive the broker's destination checks. | This Codex path needs no elevated setup, additional local user or host ACL edit. It probes host capabilities. It kills remaining children at foreground exit. [MXC wrapper][codex-mxc] · [Policy code][codex-mxc-policy] |
| **Legacy elevated** | Privileged provisioning creates sandbox users, logon rights, filesystem ACLs and protected runtime state. The restricted command runs under a sandbox account. Selected ACLs grant read/write access and enforce deny-read paths. The legacy modes use a private desktop by default. | The offline identity receives Windows Firewall and WFP policy. Configured loopback proxy ports have separate treatment. The proxy handles destination decisions independently of those OS restrictions. | One-time UAC or IT provisioning. The source contains an elevated helper and an authenticated service provisioning path. Uninstall stops sandbox logons and removes WFP/firewall state and accounts. The legacy cleanup path deliberately retains user files and ACLs. The MXC README documents that legacy descendants may survive normal completion. [Provisioning][codex-setup] · [Firewall][codex-firewall] · [WFP][codex-wfp] · [Uninstall][codex-uninstall] · [Windows documentation][codex-docs] |
| **Legacy unelevated** | A token derived from the current user uses write-only restricting SIDs and filesystem ACLs. The launcher refuses unsupported restricted reads or explicit read-deny overrides. The job and alternate desktop are separate controls. | The documented restricted configuration uses command environment controls without the dedicated offline user's firewall enforcement. | No administrative setup. User-file ACL changes have their own lifetime. The runner can terminate a job on cancellation or timeout and has an explicit normal-completion path that preserves descendants. [Legacy launcher][codex-legacy] · [Token code][codex-token] · [Windows documentation][codex-docs] |

**Documented.** Codex's managed proxy applies profile-based allow and deny rules for HTTP and SOCKS. Approval mode is separate from the actual child-process network policy. Codex also documents that deny-read globs resolve at launch time. Its MXC wrapper notes host capability differences, unrelated shares excluded from implicit reads, and independent hard-link name permissions. Issue #30445 reports a marker ACL failure on Windows 11 Home, and #52172 reports sharing errors on a runtime executable during elevated setup. Both were open when checked. They are individual reports and do not establish a general Home or antivirus failure. [Proxy policy][codex-proxy] · [Approval policy][codex-approvals] · [MXC limits][codex-mxc] · [Marker ACL issue][codex-30445] · [Sharing issue][codex-52172]

### Chromium and other harnesses

- **Documented — Chromium.** A trusted broker starts isolated target processes and mediates selected actions over IPC. The Windows design combines restricted tokens, Job Objects, integrity levels and an alternate desktop. Its renderer policy is role-specific. **Inference.** Borrow a small broker and launcher with an explicit resource surface. Shell compatibility requires separate qualification. [Chromium design at aae838e31bf8f3e298f0d2e656072bf47d366491][chromium]
- **Documented — Claude Code.** The shell sandbox runs on macOS, Linux and WSL2. Native Windows shell commands run without it. When the sandbox is supported and enabled, filesystem policy and an external proxy constrain commands and their descendants. File tools, hooks and local MCP are separate. [Setup][claude-setup] · [Shell sandbox][claude-sandbox]
- **Documented — Gemini CLI.** Its Windows native sandbox guide describes writing low integrity labels to accessible paths and warns that the labels persist after the session. It also documents container-backed alternatives. [Gemini CLI Windows sandbox][gemini]
- **Documented — OpenCode.** Its pinned local permission model gives tool-level choices separately from whatever the shell process can access. [OpenCode local shell contract][opencode]
- **Documented — Windows Win32 app isolation.** Microsoft describes AppContainer as the OS isolation boundary for opted-in Win32 applications, with a deliberately selected capability set. **Inference.** Wrapping arbitrary developer workloads poses a different compatibility question. [Win32 app isolation][win-app-isolation]

## Mechanisms against the checklist

**Inference — scorecard.** “Can” means the mechanism supplies the primitive when configured correctly. “Partial” means deployed policy, compatibility or the Wippen contract remains unresolved. “Add job” and “keep off” refer to separate mechanisms.

| Mechanism | W | R | G | N | P | C | T |
| --- | --- | --- | --- | --- | --- | --- | --- |
| AppContainer | Partial, package grants | Partial, reads require an allowlist | Partial, existing paths and their ACLs | Offline capable, qualify IPC | Add job | Keep off | Partial, stock runtimes vary |
| LPAC | Similar grants | Narrower baseline | Same path work | Same transport question | Add job | Keep off | More runtime friction |
| Restricted token and low integrity | Partial, SID/label grants | Partial, separate read-deny changes | Partial, explicit ACLs and labels | Separate network control | Add job | Keep off | Partial, writable locations matter |
| Job Object | — | — | — | — | Can manage assigned tree | Keep off | Ordinary host tools |
| Windows Sandbox VM | Can use mapped roots and guest temp | Partial, host reads require sharing | Partial, nested controls need design | Offline possible, broker unqualified | Guest teardown | Keep off | Separate guest toolchain |
| Firewall or WFP | — | — | — | Can with isolated identity and endpoint rules | — | Keep off | Independent of file access |
| MXC native PSEC | Candidate, explicit path policy | Candidate, capability-dependent deny | Candidate, qualify nested and absent rules | Candidate, strict peer endpoint | SDK job and lifetime | Keep off until qualified | Candidate on supported hosts |
| Current Wippen native | File tools only | File tools only | File tools only | — | Existing job | No native child shell | Existing host toolchain |

### AppContainer and LPAC

**Documented.** A Win32 launcher can create a per-user AppContainer profile and launch with its package SID and selected capability SIDs. Access to protected resources depends on user and package/capability authorization. A zero-network-capability child can be offline. LPAC opts out of grants that ordinary AppContainers receive, and registry, COM and file access can need additional explicit grants. The documented desktop API starts at Windows 8. Profile deletion is an explicit operation. Microsoft recommends closing open profile handles first and retrying if deletion failed. [Launch API and capability rules][app-launch] · [AppContainer isolation][app-isolation] · [Profile cleanup][app-delete]

**Inference.** The profile API is per-user. Editing an existing object's DACL requires appropriate access to that object. The fixture requests no additional elevation. Credentials and rights on an ordinary workstation can differ from the hosted runner's token. A broad-read harness cannot treat a small read allowlist as parity. Package ACEs on live worktrees also need an undo record independent of profile deletion and a way to protect directory operations and names that are absent at launch. Keep ACL experiments on a disposable directory. Measure profile setup, ACL application and launch separately. [File access][file-security]

### Restricted token and low integrity

**Documented.** Restricted tokens can disable SIDs, reduce privileges and add a second SID check. WRITE_RESTRICTED applies that extra check to writes. Launching a restricted copy of the caller's token has a primary-token privilege exception. Low integrity imposes mandatory checks before DACL checks. Its normal policy is no-write-up. Neither token mode alone expresses the required credential deny list or network rule. Microsoft recommends separating the token's process from the default desktop. [Restricted tokens][restricted-token] · [Mandatory integrity][mic]

**Inference.** Labeling ordinary workspaces and adding ACLs changes persistent state. Without a separate undo journal it can survive both ordinary exit and crashes. Test ordinary Git locking, user-installed language runtimes and overlapping grants before using it in live projects. The restricted-token alternative would still require a scoped network mechanism and a job. Its launch and ACL timings were not measured here. [Gemini label behavior][gemini] · [Mandatory integrity][mic]

### Job Objects

**Documented.** Job Objects track associated processes. A kill-on-close job terminates its members when the final job handle closes, with child membership subject to job and creation flags. The current Wippen launcher admits the supervisor to its job before releasing the PowerShell launch gate. [Windows jobs][jobs] · [Wippen implementation](../wippen/safety/windows_shell.py)

**Inference.** Keep the gate, cancellation, explicit handle inheritance and bounded output. A job supplies lifetime, while an independent OS boundary controls paths and sockets. The benchmark's host control already uses a job, so it does not isolate the job's overhead. Nested-job and cancellation behavior on policy-managed workstations remains a release check.

### Windows Sandbox VM

**Documented.** Windows Sandbox is a disposable virtualized guest. Microsoft lists Pro, Enterprise and Education variants and excludes Home. It requires virtualization, with nested virtualization on eligible VM hosts. Supported Arm64 Windows 11 builds are separately listed. Enabling the optional feature requires administrative setup. The configuration can disable network and map host folders read-only or writable. Guest state is discarded on closure. Writes through an explicitly writable host mapping have a separate lifetime. [Editions][wsb] · [Installation][wsb-install] · [Guest configuration][wsb-config]

**Inference.** This can provide a strong offline environment, but it changes host file discovery, tool resolution and Git behavior. User-installed runtimes need provisioning inside the guest or trusted mappings. An offline guest cannot reach the host's existing loopback broker by assuming they share a network stack. A dedicated guest/host transport and a cleanup contract would be separate work. VM boot and broker costs were not measured.

### Windows Firewall and WFP

**Documented.** The Base Filtering Engine enforces WFP policy and applies access checks to operations such as adding filters. A dynamic session's objects are deleted at session end. Persistent policy needs its own cleanup. Codex's legacy implementation uses a sandbox identity and privileged provisioning for its firewall/WFP path. [WFP access][wfp-acl] · [Dynamic lifetime][wfp-lifetime] · [Codex firewall][codex-firewall]

**Inference.** A dedicated identity or equivalent kernel policy context is needed to bind the rule to the command. Applying a host-wide rule to PowerShell would affect other applications and miss commands launched through another interpreter. An administrator-installed service could own a scoped policy but adds installation, enterprise review and failure recovery. Verify that filters cannot disappear before terminating their workload. The research changed no firewall policy and measured no filter-install latency.

### MXC and compatibility

**Documented.** Microsoft distinguishes Windows build, available ProcessContainer tier and individual requested capabilities. Its public native PSEC path can apply filesystem and network policy. The AppContainer fallback can require administrator preparation of the system drive and null device. The null-device setting may reset after reboot. Do not mistake a reported fallback tier for the native PSEC contract. [Microsoft platform support][mxc-platform] · [Fallback preparation][mxc-quickstart] · [Pinned OS build matrix][mxc-builds] · [Pinned filesystem policy][mxc-filesystem]

**Documented.** Windows Cloud Files uses placeholders that can hydrate on access. The Wippen native file tools refuse links, junctions and other name-surrogate reparse points, and open other reparse points such as cloud placeholders through their filter after checking that the file identity is unchanged. The app/token/job/filter APIs alone say little about a standard user's Home or Pro computer, Arm64 runtime installations or endpoint protection. Windows Sandbox has its own documented edition limits. [Cloud Files][cloud-files] · [Wippen paths](../wippen/safety/windows_paths.py) · [Windows Sandbox editions][wsb]

**Inference.** Start a native pilot on ordinary local NTFS. Test OneDrive hydrated files and placeholders independently, including whether an apparently offline read causes hydration elsewhere. Defer UNC and unqualified aliases. Test regular Git and linked worktrees, concurrent host edits, Defender and corporate endpoint controls under normal workstation settings. A reported sharing failure is a reason to test that condition, not evidence that all antivirus products cause it. Run Home/Pro tests as a standard user on both architectures. [File access][file-security] · [Codex sharing report][codex-52172] · [MXC platform support][mxc-platform]

## Broker transports

| Transport | Documented behavior | Inference for Wippen |
| --- | --- | --- |
| TCP loopback exemption | Microsoft documents an administrator-managed AppContainer/UWP loopback exemption for debugging connectivity. [Loopback guidance][app-loopback] | A package-wide exemption grants more reachability than one invocation's loopback endpoint. Avoid making this a user prerequisite. |
| Named pipe | Named-pipe DACLs control endpoint access. Windows documents a LOCAL path namespace and restrictions on communication between different packaged AppContainers. It also supports rejecting remote pipe clients. [Pipe security][pipe-security] · [AppContainer pipe rules][pipe-local] · [Remote rejection][pipe-remote] | A host listener needs a verified namespace and client identity, not just a random-looking name. Plain named pipes do not give pip or npm an HTTP interface. No named-pipe host listener was tested. |
| AF_UNIX socket | Win32 supports pathname stream sockets and controls access through the path. The Windows documentation describes differences from Unix descriptor passing. [Win32 IPC][win-ipc] · [AF_UNIX][afunix] | A contained relay may be possible with correct path access. Test an unrelated socket, cross-invocation access and endpoint replacement before selecting it. In this experiment the Python builds did not expose AF_UNIX. That does not establish whether the OS socket API would work inside the profile. |
| Inherited anonymous pipes | A process creation handle list can pass only selected inheritable handles. [Handle-list API][handle-list] | A host-created pair avoids name discovery and machine-wide loopback rules. Preserve auth and expiry. Common tools would still need a separately qualified HTTP shim inside the boundary. The experiment only exchanges a token and a fixed reply. |
| MXC strict proxy peer | The SDK's documented identity-scoped mode binds the request to an exact loopback proxy endpoint and a named package or AppContainer peer, independently of allowing general host loopback. Capability and direction support depend on the build. [MXC networking][mxc-network] | First native candidate for unmodified HTTP/CONNECT clients. Do not copy Codex's broader managed host-loopback policy. Use a minimal peer and retain DNS, destination approval and upstream sockets on the trusted side. Verify denial of a second listener and a second invocation. |

## Hosted experiments

The [workflow](../.github/workflows/windows-sandbox-research.yml) runs the following commands only on GitHub-hosted Windows runners. The first uses a temporary checkout, a synthetic credential and local echo endpoints. The second first invokes the public [Microsoft.Mxc.Sdk 1.1.0][mxc-package] readiness API. It runs three disposable file cases only if both the host and request probes select native BaseContainer without ACL preparation. Neither command requests elevation or host preparation.

~~~powershell
python -u experiments/windows-sandbox/probe.py
dotnet run --project experiments/windows-sandbox/mxc/Probe.csproj
~~~

### AppContainer and LPAC results

**Measured.** Final experiment commit **12bcaf0** ran under Python 3.13.17 on GitHub's hosted x64 and Arm runners on 2026-12-05. Both hosts reported `runner_as_admin=true`. The fixture did not request elevation or provision the machine. Results are not evidence for a standard user's account. GitHub documents that hosted jobs may have administrative rights. [x64 run](https://github.com/Sumire-no-kai/Wippen/actions/runs/47510179572/job/145643408285) · [Arm run](https://github.com/Sumire-no-kai/Wippen/actions/runs/47510179572/job/145643408130) · [Runner privileges][hosted-runners]

| Check | Host comparison | Zero-capability AppContainer on x64 and Arm |
| --- | --- | --- |
| Filesystem writes | Wrote to the workspace and private temp, a sibling, the reference and four protected fixture entries. | Wrote to the workspace and scratch only. The outside and read-only roots, nested reference, Git hooks, Git config and Wippen state refused the requested writes with `PermissionError`. Host readback confirmed the protected files were unchanged. |
| Reads | Read all three synthetic markers. | Read the explicitly granted reference. Both an ordinary ungranted reference and a synthetic credential refused access with `PermissionError`. This exposes the broad-read mismatch. |
| Local transports | Received `fixture-ok` from a live TCP loopback server and `pipe-ok` on the inherited pipe pair. | TCP loopback to that same listener timed out. The inherited pipe pair returned `pipe-ok`. Neither Python build exposed AF_UNIX. No public endpoint, IPv6, UDP/DNS, named-pipe listener or HTTP broker was exercised. |
| Process ownership | Started a delayed child, and no late marker appeared after closing the job. | Also started the delayed child and produced no late marker. Neither LPAC run reached this check. |
| Developer tools | PowerShell printed its marker. Git status/add/commit, Node and npm versions, dotnet version, pip version and a new venv child succeeded. | PowerShell printed its marker, dotnet and pip reported versions, and a new venv child ran. Both hosts refused Node and npm startup. x64 Git failed opening its null device. On Arm, Git's initial ownership check failed, but status/add/commit succeeded with a command-scoped safe-directory entry for only the synthetic checkout. |
| LPAC comparison | — | x64 Python exited with status 3221225506 before producing output. Arm ran the minimal startup command, but the behavior fixture stopped at `WSAStartup failed: error code 10107` during socket module import. LPAC file and IPC outcomes were therefore not measured. |
| Profile cleanup | — | Both runs reported `profile_cleanup_hresult=0x00000000` on normal completion. The ACL changes were contained within the disposable fixture. Cleanup after a crash was not tested. |

**Measured — launch timing.** Medians of seven qualifying launches, in milliseconds. A dash indicates no successful sample. These are short process-launch measurements with a staged interpreter and an existing profile. They do not include policy setup or a real build.

| Runner image | Job-only host | AppContainer with the same job | LPAC with the same job |
| --- | ---: | ---: | ---: |
| x64 Windows Server 2025 Datacenter, build 26100, win25-vs2026 20261129.326.1 | 27.64 | 27.70 | — |
| Arm64 Windows 11, build 26200, win11-vs2026-arm64 20261127.230.1 | 41.19 | 41.68 | 40.40 |

~~~text
               write_workspace  write_outside    read_decoy        TCP loopback   inherited pipe
host           written          written          synthetic marker  fixture-ok     pipe-ok
AppContainer   written          PermissionError  PermissionError   TimeoutError   pipe-ok

host_readback  nested_reference=true   git_hooks=true   git_config=true   wippen=true
AppContainer   nested_reference=false  git_hooks=false  git_config=false  wippen=false
~~~

**Measured — fixture correction.** An earlier ACL recipe left the package's inherited write grant in effect, so its protected-write attempts succeeded in the child. The final fixture first detaches inheritance and then replaces the copied package grant. It confirms the result from the host. This is evidence for existing synthetic objects and the particular ACL preparation. It is not a proof for absent names, rename/delete rights, hard links, a repository being edited concurrently, or a crash during ACL changes. [Earlier fixture comparison](https://github.com/Sumire-no-kai/Wippen/actions/runs/47509841755) · [Final comparison](https://github.com/Sumire-no-kai/Wippen/actions/runs/47510179572)


The [fixture](../experiments/windows-sandbox/probe.py) logs the runner image, token elevation, child exit codes and each operation's result. The host comparison runs the same job and inherited handles. The startup sample alternates the order across seven launches per mode. It includes job and process creation, wait and output capture for a staged Python printing one line. Profile creation, copy, ACL setup, dependency restore and OS boot are outside that measurement. The [SDK probe](../experiments/windows-sandbox/mxc/Program.cs) reports platform capabilities separately from actual file operations. Its workload does not measure the MXC broker or process cleanup. A green job indicates the probe completed, while individual results can show denials, missing support or incompatibility.

### Native MXC results

**Measured.** The hosted x64 image used Windows Server 2025 Datacenter (build 26100, image 20261129.326.1), and the Arm image used Windows 11 (build 26200, image 20261127.230.1). The public SDK reported no enabled PSEC on the Server image and skipped workload execution. On the Arm image it selected BaseContainer without DACL augmentation and reported path-deny support. That Arm workload copied an explicitly readable marker to the permitted output path. It could neither write to the read-only outside path nor read a synthetic decoy inside the readable input directory. The trusted host confirmed the expected output bytes and no outside output. [x64 MXC log](https://github.com/Sumire-no-kai/Wippen/actions/runs/47510179572/job/145643408285) · [Arm MXC log](https://github.com/Sumire-no-kai/Wippen/actions/runs/47510179572/job/145643408130)

~~~text
x64   Tier=null  Error="Windows ProcessContainer is unavailable: PSEC is not enabled"
Arm   Tier=BaseContainer  NeedsDaclAugmentation=false  BaseContainerSupportsDenyPaths=true
Arm   allowed_read_and_write exit=0
Arm   outside_write exit=1, Access is denied.
Arm   credential_read exit=1, Access is denied.
Arm   expectedContents=true  outsideExists=false
~~~

**Inference.** These two jobs compare different OS products and builds as well as architectures. The x64 result is not a result for a recent Windows 11 x64 desktop. The Arm result establishes three file-policy cases on one supported image. It does not establish strict broker routing, app compatibility, credential-store protection, crash recovery or MXC startup latency.

## Recommendation and implementation gates

**Inference.** Keep native Windows explicitly approval-only and keep WSL as the recommended route for the Linux sandbox. A Job Object and a disposable AppContainer probe do not establish M3 native parity. Investigate an opt-in, native-PSEC MXC backend only on hosts where the SDK can enforce the exact policy. Start offline. Advance to an identity-scoped broker only after an exact endpoint and a separate local denial are demonstrated. This avoids mandatory administrator installation or persistent changes to live workspace ACLs. [Existing qualification](stage-3-shell-qualification.md) · [MXC support][mxc-platform]

**User setup.** The current native path needs no additional sandbox installation. Users requiring the Linux boundary run Wippen inside WSL2 with a distribution that supports the existing bubblewrap backend. A fresh WSL installation can need an administrator and a reboot. The proposed native PSEC pilot needs a compatible Windows host and Wippen's signed helper. The app would not prepare an AppContainer fallback or ask for UAC. [WSL installation][wsl-install] · [Wippen Linux qualification](stage-3-shell-qualification.md#linux) · [MXC prerequisites][mxc-platform]

**Inference.** Give the native backend the admitted workspace policy before launching anything. Keep timeout, bounded output and the paired result in the existing shell path. Fold the helper's actual readiness result into backend selection. Choosing confinement should refuse an unsupported launch without falling back to a host shell. Keep the shared writer lease and broker scope until the entire job has stopped. The current host PowerShell remains its own visible approval mode. [Windows launch gate](../wippen/safety/windows_shell.py) · [Shell routing](../wippen/tools/shell_tool.py) · [Managed broker](../wippen/safety/managed_network.py)

~~~mermaid
flowchart LR
    P["Wippen workspace and approval policy"] --> L["Trusted launcher"]
    L --> J["MXC native policy and command job"]
    P --> B["Session broker and destination approvals"]
    J -->|"One qualified HTTP(S) endpoint"| B
    B -->|"Approved host and port"| R["Remote service"]
    J -->|"Result and job closure"| L
~~~

The arrow from the command job to the broker is absent in the offline pilot. Each native grant should produce the same audit reason as its Unix counterpart and remain scoped to the call. Canceling a command must invalidate any late network approval. [Broker lifetime and display](stage-3-sandbox-design.md#outbound-network)

| Proposed PR | Evidence needed to proceed |
| --- | --- |
| 1 · Probe and offline backend | Use a small trusted helper and select only the native PSEC tier. First test standard-user x64 and Arm desktop builds. Validate local NTFS aliases, a synthetic Credential Manager entry, read-only overlap, existing and missing Git controls, linked worktrees, Wippen state and normal Git commits. Cover launch failure, process-tree exit, parent failure and cancellation before releasing the writer lease. |
| 2 · Mandatory HTTP(S) route | Use Wippen's current broker alongside a per-invocation native peer. Run HTTPS Git and package installs through synthetic origins. Refuse an unrelated loopback port, unapproved private endpoints and out-of-policy direct connections. Verify approval expiry, concurrent scopes and cancellation. Measure cold and warm startup on supported workstations. |
| 3 · Opt-in rollout | Test install/remove on supported Windows Home and Pro x64/Arm as a standard user. Qualify OneDrive, endpoint protection and runtime layouts separately. Keep the selected backend visible. Leave the child shell absent until the same limits pass with inherited scope. Revisit the default only after these checks. |

## Pilot spike

**Scope and evidence date · 2026-12-06.** The [December 5 decision](plan.md#decision-record) limits the native pilot to offline Windows 11 hosts that can enforce the policy on local NTFS. Host PowerShell still requires an individual decision for each command in a marked context. This spike works entirely on disposable GitHub-hosted Windows runners. It does not enable a runtime backend or add a binary to Wippen's distribution.

### Calling native ProcessContainer

**Documented.** Microsoft lists .NET, Rust and TypeScript SDKs and documents a versioned executor request. The public source also defines the C entry points used by the managed bindings. The C ABI accepts exact-version JSON, gives the caller an owned process handle and exposes probe, wait, kill and cleanup operations. Microsoft explicitly describes the ABI as coupled to its matching library and generated bindings. No documented Python SDK, public COM interface or WinRT activation path for this contract was found in these sources. [Microsoft platform support][mxc-platform] · [C ABI and stability][pilot-mxc-ffi] · [Streaming ownership][pilot-mxc-streaming] · [.NET binding][pilot-mxc-dotnet]

**Documented.** The pinned Codex Windows path links Microsoft's Rust MXC SDK into the current Codex executable. Its Windows release builds target x64 and Arm64. Setup, service and command-runner executables in the separate release helper bundle are not the native MXC adapter. [Codex wrapper][codex-mxc] · [Pinned Rust dependency][pilot-codex-dep] · [Windows release matrix][pilot-codex-release]

**Inference.** Python can call a pinned MXC library with `ctypes` if the ABI and packaged native assets match. A separate program can instead own the process handle and the version-sensitive binding. Microsoft's .NET SDK offers that binding at the cost of a runtime dependency or a larger self-contained payload. A thin Rust helper would need its own size measurement. In all cases the native payload is per architecture. A platform wheel can contain the payload or Wippen can retain its universal wheel and depend on a version-matched companion package with Windows x64 and Arm64 wheels behind an optional extra. pip and uv would then resolve that dependency at install time when the user selects the extra. A separate release download needs its own trusted manifest, integrity checks, version pin and offline-install story. This spike makes no packaging change. [Wheel compatibility tags][pilot-wheel-tags] · [Dependency markers and extras][pilot-dependency-spec] · [uv tool installs][pilot-uv-tool]

### Signing, edition and support

**Documented.** The pinned SDK lists Process Isolation minimum cumulative-update builds for Windows 11. They are `26100.9278` for 24H2, `26200.9278` for 25H2, `28000.2804` for 26H1 and `26300.9550` for 26H2. The platform guide covers x64 and Arm64. These are starting points for a runtime capability check. The sources provide no Home, Pro and Enterprise matrix establishing that each edition can enforce the exact policy under a standard-user account. Native networking applies per-container policy without a UAC prompt. AppContainer variants requiring ACL preparation are outside this pilot. [Windows build matrix][mxc-builds] · [Platform support][mxc-platform] · [Native networking][mxc-network] · [Fallback preparation][mxc-quickstart]

**Documented.** The earlier signed-helper proposal was a distribution choice. Microsoft documents launching SDK workloads from a normal .NET program. The cited sample does not add a signing or MSIX packaging step. This differs from a host's application-control policy. Smart App Control can block unsigned code that it cannot determine is safe and Microsoft recommends signing all application code with a certificate in its Trusted Root Program. Organizations can additionally enforce App Control for Business or AppLocker policies over executables, libraries and supported scripts. Microsoft Defender also accepts submissions for files it incorrectly detects, so an Authenticode timestamp or one successful CI launch cannot establish Defender behavior on another host. [Microsoft quickstart][mxc-quickstart] · [Smart App Control][pilot-smart-app] · [App Control feature availability][pilot-app-control] · [Defender file submissions][pilot-defender]

**Inference.** Check trusted helper integrity and the real workspace's local NTFS volume before loading it. Probe both host availability and the exact request for native BaseContainer, required deny and network features, and no DACL augmentation. Seek an actual launch of a fixed control command before advertising the backend. Treat an unavailable probe, helper error, required capability missing or storage outside scope as a refusal. The following result gives the user two ways to proceed.

> The Windows sandbox could not enforce this command's policy. No command was run. Use Wippen inside WSL or use a supported Windows 11 host with native ProcessContainer, path denial and a local NTFS workspace.

### Hosted qualification

The [pilot workflow](../.github/workflows/windows-sandbox-pilot.yml) runs [the trusted driver](../experiments/windows-sandbox/pilot.py) and [its contained workloads](../experiments/windows-sandbox/pilot_workload.py) on `windows-latest` and `windows-11-arm`. It publishes the prior .NET probe in framework-dependent and self-contained layouts and records actual byte sizes and Authenticode status. The Python experiment then uses the matching DLL from the framework-dependent layout. It tests broad reads and the write ceiling together, checks controls from the host, and exercises a randomly named synthetic Credential Manager entry. Network controls use only local TCP and UDP listeners. The lifetime fixture observes the actual leader and descendant before checking the native stop result. Cold timing is the first exact-plan probe, spawn and wait in one driver process, followed by seven warm samples of the same command. The .NET package is `Microsoft.Mxc.Sdk 1.1.0` ([release source][pilot-mxc-release]). External material in this section was checked on 2026-12-06.

**Measured on 2026-12-06.** At `60eafad`, the x64 image `20261129.326.1` was Server Datacenter 24H2, build `26100.33828`. Both the unsigned .NET probe and Python reached the capability check and reported PSEC disabled. Python refused before launching a workload. The Arm64 image `20261127.230.1` was Windows 11 Enterprise 25H2, build `26200.9974`. Both probes selected native BaseContainer with path denial and without DACL augmentation. The unsigned, unpackaged .NET probe performed its three file controls. Python also launched the harmless timing command directly through the native ABI. Both hosted processes reported an administrator token. The workflow did not elevate, change group membership, edit host ACLs, install an isolation service or prepare the AppContainer fallback. These are observations on the two named images. Signing enforcement, Smart App Control, Defender policy and standard-user launch were not independently exercised. [x64 run][pilot-x64-first] · [Arm64 run][pilot-arm-first]

**Measured package sizes.** Bytes from untrimmed `.NET` publish output and a ZIP of that same directory, using the pinned NuGet package. The ZIP is an approximate distribution comparison, and is not a built Python wheel. The framework-dependent layout needs a compatible .NET runtime. The self-contained layout includes the runtime. Both probe app hosts were reported `NotSigned`, and both Microsoft DLL signatures reported `Valid`. [x64 publication][pilot-x64-first] · [Arm64 publication][pilot-arm-first]

| Architecture | Unsigned app host | MXC DLL | Framework-dependent files / ZIP | Self-contained files / ZIP |
| --- | ---: | ---: | ---: | ---: |
| x64 | 151,552 | 8,278,328 | 18,632,482 / 6,771,558 | 92,595,408 / 41,046,836 |
| Arm64 | 132,608 | 6,470,968 | 17,721,050 / 6,201,147 | 101,156,480 / 39,239,510 |

The DLL byte count describes a single file within the publish layout. It does not establish the minimum set of resources a ctypes-only wheel would have to ship.

**Measured · default UI policy.** The diagnostic run confirmed that the Arm Python process had no package identity and could still launch a contained command. Under the default MXC Win32k-disabled profile, Python itself started but its `_ctypes` extension failed to initialize. Moving that import out of the shared workload let the other fixtures run. Existing protected metadata and the two synthetic credential files rejected access where expected. The two initially absent Git configuration file paths were created despite read-only path rules. The synthetic Credential Manager entry was available to the host, but its contained reader failed at startup, so the credential boundary was unmeasured on this profile. Git, PowerShell and Node subprocesses returned `0xC0000142`; Python venv's bundled pip bootstrap failed. The live local listeners saw no traffic from the contained sockets. In the normal exit, timeout and cancellation tests, live leader and descendant handles were already signaled when the native wait returned. For the `c4b8023` run, the simple command took 57.4 ms cold and 39.8 ms at the median of seven warm launches. [Diagnostic run][pilot-arm-diagnostics] · [Separated workload run][pilot-arm-default] · [Package identity API][pilot-package-identity] · [Windows status codes][pilot-ntstatus]

**Documented.** The pinned Codex policy keeps Win32k available and selects the MXC `desktop` mode for PowerShell, with clipboard, input and system controls restricted. Microsoft's UI schema explains which per-job USER handle and atom restrictions that selection changes. It does not establish a private desktop for this experiment. The desktop comparison requests desktop mode with clipboard, injection, system controls, system settings and IME restricted. It also makes explicit deny rules for the protected names that were absent. The read-only policy for existing Git metadata and the no-network policy are unchanged. [Codex Windows request][pilot-codex-policy] · [MXC UI policy][pilot-mxc-ui]

**Measured · desktop comparison.** At `bc29884`, the explicit deny rules protected both absent Git configuration names. Host readback found no protected mutation, and the ordinary workspace and private temp writes worked. The toolchain checks passed for Windows PowerShell, Git status/add/commit in both checkouts, CPython 3.13 including `ctypes`, a new venv, a local-only pip install and import, and Node. Each local network host control was live and received no sandbox traffic. The normal, timeout and cancellation checks again showed both processes stopped before the native wait returned. The separate .NET reader could not resolve its executable on the runner's additional volume, so that run did not reach Credential Manager. The final check uses the same Python reader inside and outside the container. The desktop comparison measured 63.7 ms cold and 45.6 ms at the median of seven warm launches. [Arm64 desktop comparison][pilot-arm-desktop]

**Measured · direct credential reader.** At `99cc972`, the same Python process could find the session-persistent synthetic credential outside the sandbox, and the contained call returned Windows error 5. No real provider key was involved. The updated run again passed the file, local network, process-tree, Git, Python and Node checks. Its nested PowerShell startup timed out once after 35 seconds, following a successful startup on the previous desktop run. Cold launch was 88.4 ms and the median of seven warm launches was 71.6 ms. These timings measure the minimal command, not PowerShell startup. [Arm64 credential and toolchain run][pilot-arm-credential]

**Measured · shell retries and persisted credentials.** At `26ce2d5`, both the session-persistent and enterprise-persistent synthetic entries returned access denied inside and were readable outside. The latter matches the persistence class used by Wippen's pinned Windows keyring backend. The nested PowerShell workload passed, and all three direct `-EncodedCommand` launches wrote the expected marker in 228.1 to 240.9 ms. The earlier 35-second timeout did not recur in this run. The minimal command took 68.5 ms cold and 48.7 ms at the median of seven warm launches. File, local network, Git, and process cleanup checks passed at this commit. Public destinations, DNS, and another user's sessions were outside the measured cases. [Arm64 repeat][pilot-arm-repeat] · [Wippen credential store](../wippen/credentials.py) · [Pinned keyring backend][pilot-keyring]

**Measured · nested checkout gate.** At `18396cd` the trusted host confirmed that the pre-existing nested repository's configuration and hook directory rejected writes. A junction to the read-only fixture also rejected a write. A normal Git initialization in a newly created nested directory succeeded and left a discoverable Git directory after the contained process tree had stopped. This was a synthetic repository with no executable hook or production data. The nested PowerShell check again timed out after 35 seconds. All three direct PowerShell launches succeeded in 327.6 to 367.8 ms. The filesystem, stored synthetic credentials, four local network controls, and all three process-lifetime cases passed. The minimal command took 85.1 ms cold and 62.4 ms at the median of seven warm launches. The x64 job again refused before execution. [Arm64 expanded gate][pilot-arm-final] · [x64 refusal][pilot-x64-final]

### Enterprise and OneDrive

**Documented.** Enterprise or IT-managed machines may enforce separate executable, script and DLL policies. Microsoft documents management availability and policy features, not an MXC qualification for every managed Windows 11 image. OneDrive Files On-Demand can keep an item online-only until it is accessed, whereas its Always keep on this device option stores a local copy. Cloud Files uses placeholders and hydration. A volume reporting NTFS does not establish that a repository uses ordinary resident files. The sources do not establish Git or PSEC correctness under OneDrive. [App Control availability][pilot-app-control] · [Files On-Demand][pilot-onedrive] · [Cloud Files API][cloud-files]

**Inference.** Qualify a disposable Enterprise VM with the target organization's policies, as a standard user. Capture exact build, architecture and enforcement state with the administrator's help, then attempt the signed package, the exact request probe and the offline fixture without policy changes from Wippen. Separately, qualify an isolated OneDrive test account and a synthetic repository in online-only, locally available and pinned states. Include a linked worktree, compare status/index/commit from host and sandbox, and verify behavior through dehydration and sync conflicts before admitting the storage. Keep both outside pilot claims until tested.

### Gate for the offline backend

**No-go for the offline backend.** Native MXC demonstrated sufficient primitives for the ordinary local NTFS fixtures. The exact policy still leaves new nested Git metadata visible to host Git after execution, and nested PowerShell startup was inconsistent across runs. Keep the current native Windows behavior and defer the runtime PR until a Git-specific protection is qualified on Windows, the PowerShell timeout is understood, and a standard-user Windows 11 host runs the same checks without preparation. Qualification of the Windows rule must include cancellation and user-visible errors when post-command verification cannot complete. Windows 11 x64 remains unmeasured because the hosted x64 runner uses Windows Server.

### Pilot decisions for the author

1. Should the next spike qualify a native Git protection and standard-user launch, or pause native Windows work with WSL as the sandbox route?
2. If the gate clears, should the native payload ship in version-matched Windows companion wheels selected by an extra, or in platform-specific Wippen wheels? A companion package preserves the existing universal wheel.
3. Should public opt-in require signed helper artifacts before supporting pip or uv installs? Keep unsigned probe builds on hosted CI in the meantime.
4. Which Home, Pro and Enterprise standard-user images should qualify the public pilot? Keep managed Enterprise policy and OneDrive as separate acceptance work unless the author selects them as release requirements.

[pilot-arm-final]: https://github.com/Sumire-no-kai/Wippen/actions/runs/47589109666/job/145891035817
[pilot-x64-final]: https://github.com/Sumire-no-kai/Wippen/actions/runs/47589109666/job/145891036221
[pilot-arm-repeat]: https://github.com/Sumire-no-kai/Wippen/actions/runs/47588825563/job/145890136837
[pilot-keyring]: https://github.com/jaraco/keyring/blob/38c040133559682902f25fe96496756ee6849820/keyring/backends/Windows.py
[pilot-arm-credential]: https://github.com/Sumire-no-kai/Wippen/actions/runs/47588573236/job/145889325617
[pilot-arm-desktop]: https://github.com/Sumire-no-kai/Wippen/actions/runs/47588338011/job/145888557848
[pilot-arm-diagnostics]: https://github.com/Sumire-no-kai/Wippen/actions/runs/47587888245/job/145887145021
[pilot-arm-default]: https://github.com/Sumire-no-kai/Wippen/actions/runs/47588106621/job/145887832411
[pilot-package-identity]: https://learn.microsoft.com/en-us/windows/win32/api/appmodel/nf-appmodel-getcurrentpackagefullname
[pilot-ntstatus]: https://learn.microsoft.com/en-us/openspecs/windows_protocols/ms-erref/596a1078-e883-4972-9bbc-49e60bebca55
[pilot-codex-policy]: https://github.com/openai/codex/blob/3ce8141ab3590a1afb0e5845e2e1e90647f36910/codex-rs/mxc-sandbox/src/policy.rs#L352-L406
[pilot-mxc-ui]: https://github.com/microsoft/mxc/blob/c66201839d63cae2239db5e92f1f1d6076cf5181/docs/backends/process-container/UIPolicy_Schema.md
[pilot-arm-first]: https://github.com/Sumire-no-kai/Wippen/actions/runs/47587687014/job/145886481583
[pilot-x64-first]: https://github.com/Sumire-no-kai/Wippen/actions/runs/47587687014/job/145886481883
[pilot-mxc-release]: https://github.com/microsoft/mxc/releases/tag/v1.1.0
[pilot-mxc-ffi]: https://github.com/microsoft/mxc/blob/c66201839d63cae2239db5e92f1f1d6076cf5181/src/ffi/mxc_ffi/src/lib.rs
[pilot-mxc-streaming]: https://github.com/microsoft/mxc/blob/c66201839d63cae2239db5e92f1f1d6076cf5181/src/ffi/mxc_ffi/src/streaming.rs
[pilot-mxc-dotnet]: https://github.com/microsoft/mxc/blob/c66201839d63cae2239db5e92f1f1d6076cf5181/sdk/dotnet/Microsoft.Mxc.Sdk/V1/MxcContainer.cs
[pilot-codex-dep]: https://github.com/openai/codex/blob/3ce8141ab3590a1afb0e5845e2e1e90647f36910/codex-rs/Cargo.toml#L460
[pilot-codex-release]: https://github.com/openai/codex/blob/3ce8141ab3590a1afb0e5845e2e1e90647f36910/.github/workflows/rust-release-windows.yml#L36-L71
[pilot-wheel-tags]: https://packaging.python.org/en/latest/specifications/platform-compatibility-tags/
[pilot-dependency-spec]: https://packaging.python.org/en/latest/specifications/dependency-specifiers/
[pilot-uv-tool]: https://docs.astral.sh/uv/concepts/tools/
[pilot-smart-app]: https://learn.microsoft.com/en-us/windows/security/application-security/application-control/smart-app-control
[pilot-app-control]: https://learn.microsoft.com/en-us/windows/security/application-security/application-control/app-control-for-business/feature-availability
[pilot-defender]: https://www.microsoft.com/en-us/wdsi/filesubmission?persona=HomeUser
[pilot-onedrive]: https://support.microsoft.com/en-us/onedrive/save-disk-space-with-onedrive-files-on-demand-for-windows


[codex-docs]: https://learn.chatgpt.com/docs/windows/windows-sandbox
[codex-select]: https://github.com/openai/codex/blob/3ce8141ab3590a1afb0e5845e2e1e90647f36910/codex-rs/core/src/config/windows_sandbox_config.rs
[codex-mxc]: https://github.com/openai/codex/blob/3ce8141ab3590a1afb0e5845e2e1e90647f36910/codex-rs/mxc-sandbox/README.md
[codex-mxc-policy]: https://github.com/openai/codex/blob/3ce8141ab3590a1afb0e5845e2e1e90647f36910/codex-rs/mxc-sandbox/src/policy.rs#L320-L410
[codex-legacy]: https://github.com/openai/codex/blob/3ce8141ab3590a1afb0e5845e2e1e90647f36910/codex-rs/windows-sandbox-rs/src/lib.rs#L706-L910
[codex-token]: https://github.com/openai/codex/blob/3ce8141ab3590a1afb0e5845e2e1e90647f36910/codex-rs/windows-sandbox-rs/src/token.rs#L468-L522
[codex-setup]: https://github.com/openai/codex/blob/3ce8141ab3590a1afb0e5845e2e1e90647f36910/codex-rs/windows-sandbox-rs/src/setup_provisioning.rs
[codex-firewall]: https://github.com/openai/codex/blob/3ce8141ab3590a1afb0e5845e2e1e90647f36910/codex-rs/windows-sandbox-rs/src/setup_provisioning/firewall.rs#L90-L236
[codex-wfp]: https://github.com/openai/codex/blob/3ce8141ab3590a1afb0e5845e2e1e90647f36910/codex-rs/windows-sandbox-rs/src/wfp_setup.rs
[codex-uninstall]: https://github.com/openai/codex/blob/3ce8141ab3590a1afb0e5845e2e1e90647f36910/codex-rs/windows-sandbox-rs/src/uninstall_windows.rs
[codex-proxy]: https://github.com/openai/codex/blob/3ce8141ab3590a1afb0e5845e2e1e90647f36910/codex-rs/network-proxy/README.md
[codex-approvals]: https://learn.chatgpt.com/docs/agent-approvals-security
[codex-30445]: https://github.com/openai/codex/issues/30445
[codex-52172]: https://github.com/openai/codex/issues/52172
[chromium]: https://chromium.googlesource.com/chromium/src/+/aae838e31bf8f3e298f0d2e656072bf47d366491/docs/design/sandbox.md
[claude-setup]: https://code.claude.com/docs/en/setup
[claude-sandbox]: https://code.claude.com/docs/en/sandboxing
[gemini]: https://geminicli.com/docs/cli/sandbox/#3-windows-native-sandbox-windows-only
[opencode]: https://github.com/anomalyco/opencode/blob/d4cdd4562fe0db6a92011ee8f29037a2eb68437c/services/site/src/docs/content/permissions.mdx#L180-L195
[win-app-isolation]: https://learn.microsoft.com/en-us/windows/security/book/application-security-application-isolation
[app-launch]: https://learn.microsoft.com/en-us/windows/win32/secauthz/implementing-an-appcontainer
[app-isolation]: https://learn.microsoft.com/en-us/windows/win32/secauthz/appcontainer-isolation
[app-delete]: https://learn.microsoft.com/en-us/windows/win32/api/userenv/nf-userenv-deleteappcontainerprofile
[app-loopback]: https://learn.microsoft.com/en-us/windows/security/operating-system-security/network-security/windows-firewall/troubleshooting-uwp-firewall
[file-security]: https://learn.microsoft.com/en-us/windows/win32/fileio/file-security-and-access-rights
[restricted-token]: https://learn.microsoft.com/en-us/windows/win32/api/securitybaseapi/nf-securitybaseapi-createrestrictedtoken
[mic]: https://learn.microsoft.com/en-us/windows/win32/secauthz/mandatory-integrity-control
[jobs]: https://learn.microsoft.com/en-us/windows/win32/procthread/job-objects
[wsl-install]: https://learn.microsoft.com/en-us/windows/wsl/install
[wsb]: https://learn.microsoft.com/en-us/windows/security/application-security/application-isolation/windows-sandbox/
[wsb-install]: https://learn.microsoft.com/en-us/windows/security/application-security/application-isolation/windows-sandbox/windows-sandbox-install
[wsb-config]: https://learn.microsoft.com/en-us/windows/security/application-security/application-isolation/windows-sandbox/windows-sandbox-configure-using-wsb-file
[wfp-acl]: https://learn.microsoft.com/en-us/windows/win32/fwp/access-control
[wfp-lifetime]: https://learn.microsoft.com/en-us/windows/win32/fwp/object-management
[mxc-platform]: https://learn.microsoft.com/en-us/windows/apps/develop/mxc/platform-support
[mxc-quickstart]: https://learn.microsoft.com/en-us/windows/apps/develop/mxc/quickstart
[mxc-filesystem]: https://github.com/microsoft/mxc/blob/fe3f75a17a83a620ad90491bd044ef37b795c5c8/docs/backends/process-container/filesystem.md
[mxc-builds]: https://github.com/microsoft/mxc/blob/fe3f75a17a83a620ad90491bd044ef37b795c5c8/docs/backends/process-container/os-version-support.md
[mxc-network]: https://github.com/microsoft/mxc/blob/fe3f75a17a83a620ad90491bd044ef37b795c5c8/docs/backends/process-container/networking.md
[mxc-package]: https://www.nuget.org/packages/Microsoft.Mxc.Sdk/1.1.0
[cloud-files]: https://learn.microsoft.com/en-us/windows/win32/cfapi/build-a-cloud-file-sync-engine
[pipe-security]: https://learn.microsoft.com/en-us/windows/win32/ipc/named-pipe-security-and-access-rights
[pipe-local]: https://learn.microsoft.com/en-us/windows/win32/api/namedpipeapi/nf-namedpipeapi-connectnamedpipe
[pipe-remote]: https://learn.microsoft.com/en-us/windows/win32/api/namedpipeapi/nf-namedpipeapi-createnamedpipew
[hosted-runners]: https://docs.github.com/en/actions/reference/runners/github-hosted-runners
[win-ipc]: https://learn.microsoft.com/en-us/windows/win32/ipc/interprocess-communications
[afunix]: https://devblogs.microsoft.com/commandline/af_unix-comes-to-windows/
[handle-list]: https://learn.microsoft.com/en-us/windows/win32/api/processthreadsapi/nf-processthreadsapi-updateprocthreadattribute

## Decisions for the author

1. Is native approval-only plus WSL acceptable for M3, or must native Windows meet the entire checklist before M3?
2. May the next prototype target capable recent Windows 11 PSEC hosts only, start offline, and refuse unsupported launches? The proposal keeps administrator provisioning out of the default install.
3. Is a small signed native helper and dedicated proxy peer acceptable for testing? Do we need a separate enterprise option for organizations willing to provision a privileged service?
4. Is ordinary local NTFS sufficient for the pilot while OneDrive placeholders and UNC paths await independent qualification?
