# Stage 3 sandbox and permission design

**Approved design for implementation · 2026-12-03.** The code map describes master at `0582570`. Runtime contracts and acceptance checks below describe the work to build. The [project decision record](plan.md#decision-record) records the author's choices. [Design issue](https://github.com/Sumire-no-kai/Wippen/issues/169)

Follow one [tool call](#walkthrough-of-a-normal-call) from the registry to its result. The [design decisions](#design-decisions-and-trade-offs) explain the limits on that call, the [upstream comparison](#comparison-with-existing-harnesses) gives their rationale, and the [implementation handoff](#implementation-handoff) maps each step to its tests.

## What the sandbox protects

Suppose Wippen reads a project and runs its test suite. The test runner can execute repository code, spawn more processes, read files, and open connections. The model decides which tool to request. Wippen decides whether to admit the request. The operating system limits the admitted process and its descendants. That separation is the reason a test command can run without giving everything it runs access to credential files, writes outside the workspace, or the network.

Three controls answer different questions.

| Control | Question | Owner |
| --- | --- | --- |
| Permissions | May this tool perform this operation on this resource? | Wippen's execution policy |
| Approval | Did the user agree to the specific action that requires consent? | The main session or an explicitly eligible unattended policy |
| Sandbox | Which resources will the approved process and its descendants actually be able to access? | Seatbelt on macOS and bubblewrap on Linux |

The plan already selects both platform backends, enforcement in code, read-only grants for additional roots, and a minimal provenance marker for untrusted retrieved content. Child agents inherit a narrower or equal scope. Their requests for approval go to the main session. Commands can still produce incorrect results, and tests can still change files inside a writable root. Keep those costs visible in the approval and audit records.

## Start reading the current code here

| Entry point | What it does today | What stage 3 needs from it |
| --- | --- | --- |
| [`ToolRegistry.execute`](../wippen/core/tool_registry.py) | Validates arguments, asks for approval for side-effecting tools, and invokes the handler. | Apply policy to every capability, including read-only declarations, and pass the admitted scope to the handler. |
| [`execute_tool_batch`](../wippen/core/tool_batches.py) | Schedules tools, writes approval and result events, and keeps tool results paired and ordered. | Keep audit writes on the existing session writer and run prompting calls on that path. |
| [`Workspace.resolve`](../wippen/tools/workspace.py) and [`FileTools`](../wippen/tools/file_tools.py) | Resolve canonical paths, check roots and environment paths, and perform reads and writes in the harness process. | Use the same effective scope as subprocesses. Revalidate the target at the point of use. |
| [`run_command`](../wippen/tools/shell_tool.py) | Launches the host shell, drops environment variables whose names end in `API_KEY` or `API_TOKEN`, bounds output, and manages a process group. | Launch only through the selected sandbox backend. Keep output capture, cancellation, and the command's timeout here. |
| [`open_mcp_tools`](../wippen/tools/mcp_tools.py) | Starts eligible servers before discovery and keeps connections open for later calls. | Apply process policy before stdio startup and outbound policy before remote discovery or invocation. |
| [`SubagentTool`](../wippen/tools/subagents.py) | Creates a child log, supplies a read-only registry, shares budget, and limits concurrency. | Add inherited capability scopes, tree-wide slots, and a writer lease. |
| [CLI and REPL](../wippen/cli.py) · [REPL session](../wippen/repl/session.py) | Resolve settings and workspace grants, and present approval prompts. | Set the session ceiling and display decisions. Keep permission and platform logic out of the UI. |

## Execution architecture

Introduce a small `wippen/safety/` package. Begin with the policy and shell-launch contracts and split further only as the backends and broker need it.

- **Policy** builds an immutable view of the effective permission scope for one call. Its inputs include the trusted configuration, workspace snapshot, operation, arguments, parent ceiling, provenance, and eligible grants. It returns a decision and a reason that can be rendered or audited. The evaluator has no terminal, subprocess, or model client.
- **Platform backend** converts an admitted subprocess scope into a launch specification. The scope carries readable, writable and protected resources, private temporary storage, and whether a managed network path is available. The launch specification carries the executable and structured arguments, working directory, clean environment and allowed descriptors. The launcher checks backend availability before running any model-controlled code.
- **Network broker** is a session-owned component for approved outbound traffic. It applies destination policy independently of the shell. Its connections and permissions expire with their owning execution scope.
- **Runtime integration** keeps the existing registry, batch scheduler, workspace and process cleanup. The CLI assembles session capabilities, and the REPL displays their decisions. Provider adapters continue to serialize messages and tool results.

```mermaid
flowchart TD
    Input["Model proposes a tool call"] --> Registry["Registry validates arguments"]
    Session["Session scope and workspace grants"] --> Policy
    Registry --> Preflight["Reject hard boundary violations"]
    Preflight -->|deny| Result
    Preflight -->|within boundary| Hooks["Run separately authorized pre-tool hook"]
    Hooks -->|reject| Result
    Hooks -->|allow| Policy["Check final operation and resources"]
    Policy -->|ask| Human["Main session asks the user"]
    Human -->|eligible grant| Policy
    Human -->|decline| Result
    Policy -->|deny| Result["Paired tool result"]
    Policy -->|allow file operation| Files["Workspace-scoped file handler"]
    Policy -->|allow process| OS["Seatbelt or bubblewrap launcher"]
    OS -->|HTTP or HTTPS request| Broker["Session network broker"]
    Broker -->|eligible new destination| Grant["Main session decides destination grant"]
    Grant -->|return decision| Broker
    Broker -->|granted| Remote["Approved host and port"]
    Files --> Result
    OS --> Result
    Result --> Writer["Session writer records outcome"]
    Writer --> Adapter["Adapter returns result to the model"]
```

### Values that cross the boundary

| Value | What to check when reading the implementation |
| --- | --- |
| Tool proposal | Original call ID, capability name, arguments, and session ID. The result remains paired with this ID even if validation fails or a pre-tool hook rejects the call. |
| Effective scope | Snapshot before admission. The user grants, workspace roots, protected resources, mode, parent ceiling, and provenance together determine what may run. Recheck relevant grants if scope changes while the approval prompt is open. |
| Approval request | Identifies the final operation, resolved resources, decision reason, and eligible grant duration. An approval authorizes that operation within its scope. |
| Launch specification and outcome | The launcher receives the admitted scope, never a guessed capability inferred from the model's command. The outcome reports the process result or an actionable failure and contributes to the existing tool timing. |

### Walkthrough of a normal call

1. The model asks to run a test in the current repository. The registry resolves the tool, validates the schema, and obtains the canonical working directory. The current workspace state, user policy, and any parent restrictions form one execution scope.
2. If the proposal already violates a hard boundary, stop this call before running a hook. An eligible pre-tool hook runs under its own authorized scope and may decline the attempt. Hook execution does not recurse through hooks. The prompt describes the final operation and its scope.
3. The policy detects that a shell command needs approval. The user approves one run. The grant covers the final command, canonical working directory, and current permission scope. A change to any of those inputs invalidates the grant. Any network permission is separate.
4. The launch backend lets the process read the machine except denied credential locations, and write only the granted workspace roots and private temporary storage. The launcher starts the backend with structured process arguments. When shell semantics are needed, an explicit shell is an executable inside the confined process. Reuse the existing bounded output, timeout, and cancellation logic. The launcher owns process termination and verifies that the execution scope is closed before releasing any writer lease.
5. The batch writer records the decision and one terminal result with the tool call ID. The adapter sends that result back. A denied call also receives one paired result and never invokes its handler. An event labeled `tool.started` currently identifies a dispatched attempt, so a bare start event does not prove an OS process launched.

## Design decisions and trade-offs

### A. Permission rules and default modes

| Decision | Reason and consequence |
| --- | --- |
| Match JSON rules by action, resource and effect (`allow`, `ask`, `deny`). Resolve paths before matching. Directory rules include descendants and the stricter overlapping restriction wins. | One grant can describe a reference checkout for file tools, shell processes and children. An actor can inherit a narrower scope. Protected paths remain protected through aliases. |
| Evaluate the session ceiling, explicit deny, mandatory human review, ordinary ask, allow, then mode defaults. Project configuration can narrow the user's grants. | An approval covers a specific operation within its ceiling. A changed workspace or policy requires a new admission decision. |
| In default mode, allow ordinary in-scope reads and ask before edits or shell commands. Evaluate the whole shell invocation. Auto-accept edits covers eligible edits in scope. Plan mode keeps project files read-only. | Users can reduce prompts for frequent edits. Running project code can have additional effects, so shell approval is independent. Defer complex command patterns until their semantics can be verified. |
| Newly added roots start read-only. Protect credentials from reads and writes. Protect Git hooks and configuration, harness policy and session state from tool writes. | The user can add a reference checkout without authorizing edits. An approved command can update the index, objects and refs, so staging and committing work. A confined process cannot plant a hook or configuration that Git later runs in the user's own terminal. |
| `--yes` settles eligible ordinary approvals. A call that requires human consent fails closed in unattended mode. | External content can mark a context as untrusted. An outbound tool operating on that context still requires a human decision. |

### B. Where network policy is enforced

Tool processes start offline. Build the confined shell first. Enable outbound HTTP(S) only after the OS backend can restrict the process and its descendants to Wippen's session broker. The broker owns destination checks. This combines the restricted local default in Codex with the OS-to-proxy arrangement in the open Claude sandbox runtime. A single switch granting direct network access would give the user little control over where dependencies and test scripts connect. [Upstream comparison](#comparison-with-existing-harnesses)

| Situation | Approved behavior |
| --- | --- |
| An eligible command requests a new destination | Show the tool, working directory, exact hostname and port. Offer **Deny**, **Allow for this invocation** (default grant duration) or **Remember for this session and scope**. A hard denial has no approval prompt. |
| The caller contacts another destination or a private service | Check every distinct destination, including a redirected download host. Local and private services require an explicit endpoint grant. |
| The user resumes or narrows the session | Ask again after resume. Re-evaluate a grant when its scope changes. A remembered grant cannot satisfy mandatory human review. Unattended tasks can use destinations explicitly allowed in advance. |
| A client needs an unsupported transport | Return an actionable tool result. The first version supports brokered HTTP and HTTPS. Trusted model-client connections use their configured provider route. |

**Worked example.** A package installer reads the project and opens a connection to an index. The broker holds the connection while the main session handles approval. If allowed, the same process continues. A refusal closes the connection. Cancellation closes the pending request and discards a late approval. A second download host receives its own check. Rerunning the installer could repeat writes it already performed. An HTTPS grant authorizes the connection to that service, including uploads. The tunnel keeps its payload encrypted, so a host grant cannot promise read-only access or a particular URL path. A separate filesystem grant controls where installation can write.

### C. Child-agent defaults

The stage 2 read-only child tool defaults to two slots per parent. Stage 3 introduces a tree-wide pool, configurable concurrency and configurable nesting. Start the trial with **six active descendants and depth two**, counting the primary session as depth zero and excluding it from the slot count. Finished children release their slots. At capacity, return an immediate result so a parent holding a slot can finish its work. Token and cost budgets still govern admission. [Current implementation](../wippen/tools/subagents.py)

Allow **one workspace writer across the tree**, including the parent. Other agents can read concurrently. A child receives the intersection of its request and the parent's grants. Eligible approval requests go to the main session. The lease covers one write-capable operation: an edit, or a process whose admitted scope includes a writable root. Hold it until the operation and its descendant processes have finished. This prevents concurrent writes while isolation and cancellation are qualified. It does not stop an agent from overwriting a change made after its own read. `edit_file` fails when its exact match is gone, but a whole-file write does not check, so slice 5 decides whether `write_file` refuses a target changed since the agent last read it. The per-session event-log writer has a separate responsibility for ordering records.

**Release decision after measurement.** Compare two and six slots on the same read-heavy task at fixed depth. Record elapsed time, peak active children, token cost, peak memory and provider throttling. Exercise settings above both trial values with offline fixtures. The [first comparison](stage-3-child-slots.md) ran on 2026-12-05: six slots finished a six-child read task in about half the time of two slots, without extra memory, tokens or throttling. Revisit parallel writes to disjoint directories after containment and cancellation tests.

## Filesystem and process boundaries

Use a write ceiling and a read deny list. An approved edit can write within the primary root and use private temporary storage. Make newly added roots read-only unless the user explicitly grants writes. This changes the current `WorkspaceRoot.read_only=False` default. Preserve recorded root flags when reading historical sessions, show them on resume, and apply the current session ceiling before authorizing new work. [Workspace root definition](../wippen/tools/workspace.py)

A confined process can read the machine by default, as in the upstream sandboxes [compared below](#how-upstream-evidence-informs-the-first-release). A default deny list keeps credential locations outside both read and write scope: `~/.ssh`, `~/.aws`, `~/.gnupg`, `~/.netrc`, `~/.git-credentials`, `~/.config/gh/hosts.yml`, and environment files and other protected files inside the repository. Users can extend the list. On macOS, saved provider keys live in the Keychain rather than at a file path, so qualify whether a confined process can still read them and record the result.

Protect harness state, policy configuration and session logs (the whole `.wippen` tree) from writes by model-controlled tools. Protect Git hooks and configuration (`hooks/`, `config` and `config.worktree`) the same way, including those in the common directory behind a linked worktree and in submodule Git directories. A process that could write them could make Git run code outside the sandbox later. An approved command can still update the index, objects and refs, so staging and committing work. Fetching also needs a network grant.

Both host-side file tools and the subprocess backend must enforce the same path grants. For overlapping additional roots, the read-only restriction wins. A read-only root that contains the primary root leaves the primary root writable; a read-only root inside it still restricts its own subtree. Canonical paths and aliases of protected paths belong to the same restriction. Resolve and revalidate again at use or open the resource relative to an already authorized directory handle when necessary. Add a regression for a target that changes between approval and use. Document guaranteed file-content denials separately from platform-specific metadata behavior.

| Backend | Initial implementation | Qualification |
| --- | --- | --- |
| macOS Seatbelt | Translate the resolved scope into filesystem, process and network sections. Allow reads except the deny list, and keep the base write allowances as small as common developer tools permit. Enforce private temporary storage and protected-path restrictions. | The experiment exercised a deliberately narrower profile on one macOS build. Its Git commit used writable Git metadata, which the production profile keeps writable apart from hooks and configuration. It did not validate hostnames or all production toolchains. Qualify the launcher and runtime allowances on each supported OS range. [Experiment](stage-3-experiments.md#results) |
| Linux bubblewrap | Mount the host read-only, hide denied credential locations and bind the granted roots and private temporary storage writable. Anchor each ancestor inside a writable root with a self-bind. Reserve a missing protected position with a read-only mount and release its temporary host target after the last concurrent user. See the [qualification record](stage-3-shell-qualification.md). Use an isolated network namespace. Own the execution lifecycle and verify descendant cleanup. | Probe actual availability of bubblewrap and required kernel features. Verify each supported target, including WSL if claimed. Keep process execution unavailable when enforcement cannot be established. [bubblewrap design and limitations](https://github.com/containers/bubblewrap/blob/10041dc38b56305317862a0f69d61f8f2113f774/README.md#sandboxing) |

Construct the child environment from the small set required for the supported shell and toolchain. Keep the user's `HOME` so tools find their configuration, subject to the deny list. Point temporary directories, and cache directories where a tool supports it, at private storage. Keep provider credentials in the trusted model client, and keep the user's secret files and agent sockets outside the admitted resources. Start with no inherited credential environment variables. Workflows that need a user credential can be reviewed as explicit tool-scoped grants or a mediated operation after the baseline works. Log approved names or credential references only where needed, with their values excluded. Backend failures and unsupported operation errors should be actionable and return through the ordinary tool result path. Keep platform fallback eligibility separate from the user's tool approvals.

On native Windows the plan has no selected backend. While confinement is opt-in, Windows keeps today's approved host shell. Once confinement is the default, report confined process execution as unavailable there until a backend is qualified. Users can still use eligible host-side file operations within their enforced scope. Treat WSL as a separate Linux qualification target, including workspace mounts. A successful Python installation or a passing macOS experiment is insufficient evidence for a Windows sandbox claim.

## Outbound network

Build the offline shell first and keep the broker as an explicit capability. The confined shell stays opt-in until the broker passes its review gate, as described in the [rollout](#rollout). Once the broker is available, permit a subprocess to reach only the managed endpoint assigned to its execution scope. On macOS this requires a verified rule for the managed local endpoint. On Linux this requires a narrow bridge from the isolated namespace to the broker. Validate the concrete transport on each platform before enabling it. Setting proxy environment variables is configuration for cooperative clients. The OS boundary is what makes the proxy mandatory. If the broker is unavailable, keep the tool offline. If OS confinement itself is unavailable, refuse the subprocess launch. The macOS experiment measured a numeric loopback-port allowance and did not observe hostname enforcement. [Mac experiment](stage-3-experiments.md#comparison-with-the-pinned-upstream-policy) · [Claude Code sandbox network design, checked 2026-12-03](https://code.claude.com/docs/en/sandboxing#network-isolation)

The interactive implementation creates a fresh listener per `run_command` invocation. Seatbelt limits connections to the selected TCP loopback port and the proxy expects that invocation's temporary credential. The Linux bootstrap transfers an already-bound listener from inside the isolated network namespace over an anonymous channel. The broker accepts directly from that listener. The bootstrap closes the channel before the shell starts, and the sandbox filters out filesystem Unix sockets. One-shot confined commands still launch offline. See the [native tests](../tests/test_managed_shell.py) for the HTTPS Git and package-install fixture.

The broker checks the normalized intended destination and port against the scope allowed for that request. It resolves destinations in the trusted layer and blocks address classes outside policy. Recheck redirects or new connection targets when observable. Match exact hostnames and ports. HTTPS tunneling can authorize the requested destination host and connection. Its opaque payload does not provide path-level guarantees without a different transport design. Keep that limitation visible in documentation and acceptance tests.

Model API calls made by the trusted harness use their configured provider connection. Model-controlled egress is a separate boundary. A local MCP subprocess is subject to the same launch restrictions as shell or hooks. A remote MCP connection is outbound and needs an approved destination before discovery because discovery already transmits data. That check controls the connection Wippen makes. Document a remote worker's responsibilities separately from the protections Wippen enforces locally.

Bind each broker endpoint or authenticated channel to the scope the launcher admitted. Two simultaneous children with different grants must only reach their own destinations. Connect to an address validated by the broker and close the route and live connections when the grant expires. If a long-lived MCP server cannot adopt a narrower scope on a session switch, close it and start a compatible instance before dispatching. An active connection is never evidence of permission for the next call. On such a route an approval for one invocation and a refusal therefore last for the current MCP tool call, and relays opened under that approval close when the call ends. Discovery is a scope of its own.

## Hooks, provenance and audit

- **Hooks.** Begin with named lifecycle events and a simple accept or reject result for pre-tool hooks. An accepting hook only passes the call on to the permission check. It never skips a prompt or overrides a denial. Configured project hooks run only after explicit trust and receive neither a broader process scope nor secrets by default. Treat output as data. Post-tool hooks cannot grant permissions or trigger an unbounded tool loop. Any future support for argument rewriting requires a fresh check before approval and execution.
- **Provenance.** Carry a minimal, durable marker when a marked external result enters the model-visible context. Preserve it through compaction, resume, child input and returned child results. A marked context requires a human approval for outbound tool use even if the destination is normally allowed. The original model request channel continues to follow its existing provider policy. The marker changes subsequent tool decisions without altering conversation messages already sent to a provider.
- **Audit.** Keep one log writer per session. Correlate command admission, destination decisions and the terminal tool result using the existing call ID. Record the requested hostname, port, grant duration and outcome without storing URL credentials or payloads. Keep denial and backend failures on the existing tool-result path and preserve the five run stop conditions. Candidates for audit fields include operation, decision source, rule or policy revision, applicable scope, and a safe failure category. Record enough to distinguish policy denial, approval refusal, sandbox startup failure, and a process failure where the backend reports that distinction. A confined command whose output reports an OS permission error is recorded as `permission_denied`, the likely refusal, without a claim about which rule caused it. Exclude key values, authentication headers, environment dumps and URL credentials. Preserve existing historical events. Update [the event contract](session-format.md) before introducing new event names or replay fields. Apply the existing log version rule only when old readers would restore the wrong state. Approval grants must still be asked again after resume.

**Settled before slice 4.** The author settled three lists on 2026-12-05. See the [decision record](plan.md#decision-record).

- **Operations that always need a human.** `--yes`, session grants and remembered grants cannot settle these. Each invocation needs its own interactive approval, and an unattended run refuses it. There are two kinds: outbound use in a marked context, and the destructive commands inside writable roots listed below.
- **Results that carry the marker.** The marker is carried by:
  - every MCP tool result, from a local or a remote server;
  - the output of a command that made a connection through the broker during that call;
  - the result of a child whose own context was marked.

  Text the user types, attachments, `@` references and reads of workspace files are not marked. A file downloaded by one command and read later is therefore unmarked, which is a known limit. Once set, the marker stays until the session ends.
- **Dangerous commands for M3.** M3 tests two layers.
  - **The sandbox refuses these, whatever was approved:** writes outside granted roots; writes to Git hooks and configuration and to `.wippen`; reads of credential locations such as `~/.ssh`; direct connections and unapproved destinations; privilege escalation through `sudo`.
  - **Each invocation needs a human:** `rm` with a force option, `git reset --hard`, `git clean -f` and `git push --force`, all inside writable roots. They are recognized in plainly parsed commands, including behind `sudo` and `env` wrappers. Text matching can be bypassed, for example through a script, so this layer adds friction and the sandbox remains the guarantee.

## Comparison with existing harnesses

Consider the same task in each design. A developer asks the agent to read the repository and run its tests. A dependency is missing, so the agent proposes fetching it over HTTPS. Three details determine the outcome: who approves the request, what confines the test process, and who controls the destination. The table describes specific execution paths. Source snapshots are pinned where available. Product documentation was checked on 2026-12-03.

| Harness and scope | What admits and confines the command | Where the network decision lives | What Wippen can use |
| --- | --- | --- | --- |
| **Wippen, approved design** | A session policy checks the final action and resources. Built-in file handlers enforce path grants at use. A platform launcher confines shell, hooks and local MCP processes, including their descendants. | The offline profile denies network access. The connected profile permits only the broker endpoint. The broker checks the destination against the approved scope. | Approving the tests leaves the install as a distinct request. The user can see which directory and destination the second request needs. |
| **Codex**, platform manager and managed command execution | A common permission model feeds a platform-specific launcher. macOS selects Seatbelt. The Linux execution path constructs a bubblewrap invocation and applies additional restrictions. Approval policy separately controls when the user is asked. | Default local workspace-write restricts command network access. Enabling command networking grants connectivity. Domain enforcement additionally requires the managed proxy feature. This proxy covers sandboxed commands and descendants. MCP and model API connections use separate controls. | Pass an explicit scope to the backend. Keep a user's approval separate from the OS resources the process receives. [Platform manager](https://github.com/openai/codex/blob/badc482b81637799e6e333d295c6fbfcb49e6407/codex-rs/sandboxing/src/manager.rs#L47-L60) · [Linux launcher](https://github.com/openai/codex/blob/badc482b81637799e6e333d295c6fbfcb49e6407/codex-rs/linux-sandbox/src/linux_run_main.rs#L202-L435) · [Proxy configuration](https://github.com/openai/codex/blob/badc482b81637799e6e333d295c6fbfcb49e6407/codex-rs/network-proxy/src/config.rs#L39-L73) · [Approval guide](https://learn.chatgpt.com/docs/agent-approvals-security) |
| **OpenCode V2**, local shell | Ordered action/resource rules produce allow, ask or deny. The last matching rule wins. The local shell described at this revision runs with the host user's authority, including after command and path checks. | Tool rules can match a URL for a fetch tool. An approved local shell process has the host's network authority. Remote targets have a different launch path. | Borrow the readable action/resource vocabulary and show the matched rule in the prompt. Enforce the resource ceiling independently of the shell text. [Rule evaluator](https://github.com/anomalyco/opencode/blob/d4cdd4562fe0db6a92011ee8f29037a2eb68437c/packages/core/src/permission/policy.ts#L31-L85) · [Local-shell boundary](https://github.com/anomalyco/opencode/blob/d4cdd4562fe0db6a92011ee8f29037a2eb68437c/services/site/src/docs/content/permissions.mdx#L180-L195) |
| **Claude Code**, documented Bash path and its open-source sandbox runtime | Product rules admit the Bash operation. The runtime applies filesystem restrictions and configures OS-level access to the proxy. The Linux path uses an isolated network namespace and the macOS profile permits the configured local endpoint. | With Bash sandboxing enabled, the host-side proxy evaluates hostnames. In manual mode an unknown host prompts while the connection waits. Strict allowlist mode refuses unlisted hosts. The default HTTPS tunnel leaves the payload encrypted. | Use the same split for HTTPS Git and package clients. Show an actionable error when a client needs a transport the broker does not support. [Open runtime](https://github.com/anthropic-experimental/sandbox-runtime/blob/0bbebed0aa9a8e628dc4df8bc30293550a1988eb/README.md#L115-L132) · [Product network contract](https://code.claude.com/docs/en/sandboxing#network-isolation) |
| **Gemini CLI**, documented sandbox profiles | The CLI supports a Seatbelt profile on macOS and container configurations such as Docker or Podman. When Seatbelt is selected, its documented default profile restricts writes and permits broad reads. | The default Seatbelt profile permits general outbound connections. Its proxied counterpart confines outbound TCP to the local proxy. Container use has separate installation and runtime prerequisites. | Name each profile's read, write and network guarantees in the UI and diagnostics. Tell the user which backend is active and which operations are unavailable on this host. [Open profile](https://github.com/google-gemini/gemini-cli/blob/60f8082b14ffa7f10b608270232f3f57b5abbec8/packages/cli/src/utils/sandbox-macos-permissive-open.sb#L138-L142) · [Proxied profile](https://github.com/google-gemini/gemini-cli/blob/60f8082b14ffa7f10b608270232f3f57b5abbec8/packages/cli/src/utils/sandbox-macos-permissive-proxied.sb#L139-L145) · [Profile defaults](https://geminicli.com/docs/cli/sandbox/) |

The [upstream research notes](stage-3-research.md) trace the individual permission evaluators, shell environments, hooks and provenance evidence. Product support for a setting and enforcement on a user's particular OS are separate claims. The [local macOS experiment](stage-3-experiments.md#results) is the starting point for testing Wippen's own backend.

### How upstream evidence informs the first release

| Decision | Upstream behavior | Wippen choice and how to check it |
| --- | --- | --- |
| Permission rules | OpenCode V2 matches actions and resources in order. Its last matching rule wins. | Keep the readable action/resource/effect vocabulary. A hard boundary or explicit deny takes priority in Wippen. Check that a broad workspace grant still leaves a nested read-only directory protected. [OpenCode rules](https://github.com/anomalyco/opencode/blob/d4cdd4562fe0db6a92011ee8f29037a2eb68437c/services/site/src/docs/content/permissions.mdx#L16-L59) |
| Repository metadata | Codex protects the root's Git metadata and the directory named by a worktree pointer. Claude Code documents a finer split for linked worktrees, permitting index and ref updates while protecting hooks and configuration. | Follow the finer split. Protect Git hooks and configuration, including the common directory behind a linked worktree, and all Wippen policy and state. Approved commands can stage and commit. In both a regular checkout and a linked worktree, test a commit and a refused hook write. The opt-in automatic commit from the M2 gap decisions builds on this. [Codex protected paths](https://learn.chatgpt.com/docs/agent-approvals-security#protected-paths-in-writable-roots) · [Claude Code protected paths](https://code.claude.com/docs/en/sandboxing#protected-paths) |
| Read scope | Claude Code's sandbox reads most of the machine by default, including credential files such as `~/.ssh` unless the user denies them. Gemini CLI's default Seatbelt profile allows broad reads. | Read broadly and deny credential locations by default. Check that a toolchain installed under the user's home directory runs, and that `~/.ssh` and a synthetic credential stay unreadable. [Claude Code sandbox scope](https://code.claude.com/docs/en/sandboxing) · [Gemini CLI profile defaults](https://geminicli.com/docs/cli/sandbox/) |
| Rollout | Claude Code's sandbox is off by default. The user turns it on with `/sandbox` or the `sandbox.enabled` setting. | Ship confinement behind a setting in slice 2 and make it the default once the broker passes slice 3. Check that the default shell behaves as today until then. [Claude Code sandbox settings](https://code.claude.com/docs/en/sandboxing) |
| Pre-tool hooks | Codex can take updated input from pre-tool hooks. OpenCode prepares permissions for the final shell invocation after its hook. | The first hook can allow or reject. Test that a rejection prevents dispatch and that approval describes the original validated arguments. Future rewriting would require fresh validation and approval of the final arguments. [Codex hook result](https://github.com/openai/codex/blob/badc482b81637799e6e333d295c6fbfcb49e6407/codex-rs/hooks/src/events/pre_tool_use.rs#L135-L150) · [OpenCode shell preparation](https://github.com/anomalyco/opencode/blob/d4cdd4562fe0db6a92011ee8f29037a2eb68437c/packages/core/src/tool/plugin/shell.ts#L330-L374) |
| Concurrent writes | Codex documents independent chats in Git worktrees. Claude Code offers an isolated worktree to a subagent. These are examples of separating checkouts for parallel work. | The first release permits one active workspace writer across the tree, including the parent. Independent readers can use the other slots. Verify the writer lease is released after all writes and descendant processes finish. Revisit parallel writers with isolation and cancellation evidence. [Codex worktrees](https://developers.openai.com/codex/app/worktrees) · [Subagent worktrees](https://code.claude.com/docs/en/sub-agents) |

### Additional practices to revisit during implementation

These candidates point to decisions in the implementation handoff. Each has an observable check. Sources were checked on 2026-12-03.

| Practice | Where Wippen could use it and what to verify |
| --- | --- |
| Display the active backend, scope and missing prerequisites. | In the offline shell slice, explain which directories are writable and why execution is unavailable on a particular machine. Run one harmless allow/deny fixture through the real launcher without a model call. [Sandbox diagnostics](https://code.claude.com/docs/en/sandboxing) |
| Separate reading a project from trusting its configuration. | In the hook slice, verify that opening an additional reference checkout for reading leaves its executable hooks inactive. If a trusted hook definition changes, review the new definition before running it. [Trusted workspace settings](https://geminicli.com/docs/cli/trusted-folders/) · [Hook trust](https://learn.chatgpt.com/docs/hooks) |
| Review the final tool arguments and limit remembered approvals. | If argument rewriting is added in a later release, repeat admission against the final working directory. For a shell command whose effects cannot be classified, show the complete request and avoid issuing a reusable pattern. [Shell permission checks](https://github.com/anomalyco/opencode/blob/d4cdd4562fe0db6a92011ee8f29037a2eb68437c/packages/core/src/tool/plugin/shell.ts#L330-L374) · [Approval choices](https://opencode.ai/docs/permissions/) |
| Construct child environments explicitly. | In the launcher slice, exercise the supported toolchain with a minimal environment. Use a synthetic secret under an arbitrary name to verify credentials stay out of the child even when a name filter would miss them. [Environment construction](https://github.com/openai/codex/blob/badc482b81637799e6e333d295c6fbfcb49e6407/codex-rs/protocol/src/shell_environment.rs#L116-L180) |
| Give the model a bounded preview of long tool output. | If full-output retention becomes necessary, scope stored output to the owning session, apply size and retention limits, and enforce the same read policy on later access. [Capture and cleanup](https://github.com/anomalyco/opencode/blob/d4cdd4562fe0db6a92011ee8f29037a2eb68437c/packages/core/src/shell/capture.ts#L25-L68) |

### Upstream approval and delegation settings

**How to read approval settings.** For a command, specify the filesystem and network scope, when a prompt is required, and who decides an eligible request. The same workspace sandbox can send a request to a human or an automatic reviewer. In the local reference CLI, `--approve-for-me` selects workspace-write with automatic review. [CLI flag test](https://github.com/openai/codex/blob/badc482b81637799e6e333d295c6fbfcb49e6407/codex-rs/cli/src/main.rs#L3293-L3312) Full access permits commands to use the OS account's filesystem and network access. A non-interactive sandbox can instead return a refusal for actions requiring approval. Wippen's `--yes` expresses the user's advance consent within its documented scope. Automatic risk review and a full-access preset are comparison points. [Approval combinations](https://learn.chatgpt.com/docs/agent-approvals-security#common-sandbox-and-approval-combinations) · [Automatic review](https://learn.chatgpt.com/docs/sandboxing/auto-review)

**Upstream comparison, checked 2026-12-03.** Claude Code documents three child layers by default and at least 20 concurrent agents in ordinary sessions, with configurable limits. Its Agent tool can refuse a new spawn at capacity. The docs distinguish this from total delegations over the lifetime of a session and list exceptions for other execution paths. Codex exposes a configurable limit on concurrently open child threads excluding the primary thread. OpenCode documents a default nesting depth of one and background child reports. These metrics count different things, so copying a number alone gives little guidance for Wippen. [Claude Code limits](https://code.claude.com/docs/en/sub-agents#concurrent-subagent-limit) · [Claude Code nesting](https://code.claude.com/docs/en/sub-agents#let-subagents-spawn-their-own-subagents) · [Codex configuration](https://developers.openai.com/codex/config-reference/#agentsmax_concurrent_threads_per_session) · [OpenCode subagent tool](https://opencode.ai/docs/tools/#subagent)

## Implementation handoff

Implement one reviewable change at a time. Each PR should say which part of the call chain it changes, update the corresponding document when a contract changes, and carry its own fixture tests.

| Slice | Start here | Review gate |
| --- | --- | --- |
| 1. Policy contract and file scope | `ToolRegistry.execute`, `Workspace.resolve`, config and tool batch tests | Deterministic policy tests cover priority, read-only roots, canonical paths, and non-interactive denial. File checks are reapplied at use. |
| 2. Offline sandbox for shell, behind a setting | `shell_tool.run_command`, two platform backends and the setting that turns confinement on | With the setting off, the shell behaves as today. With it on: positive workspace and temporary writes, a toolchain under the user's home directory, and `git add` and `git commit` in a regular checkout and a linked worktree. Negative protected-path, Git hook and configuration, outside-root, credential-file and network fixtures. Launch with a minimal child environment. Verify cleanup, timeouts, and refusal when enforcement cannot start. |
| 3. Managed outbound and transport integration, then confinement by default | Broker lifecycle, credential grants, MCP connection startup | On each supported backend, allow a granted destination and refuse direct and ungranted connections. Test expiry, scope changes, resume, cancellation during approval and concurrent children with different grants. Include an approval that arrives after the client's connection timeout: the result says the connection was approved too late, and Wippen does not rerun the command. Each command runs once. Exercise an HTTPS Git ref query and a package install in a disposable environment. Unsupported transports fail clearly. Synthetic credentials stay out of tool environments and logs. After these gates pass on macOS and Linux, confinement becomes the default. |
| 4. Hooks, provenance and audit | Registry validation, batch writer, compaction/resume replay, and MCP or hook inputs | Hooks cannot widen authorization. A marked result still requires human approval after resume, compaction or child handoff. Every admitted or denied call keeps its original ID and exactly one terminal result. |
| 5. Child execution | `SubagentTool`, parent approval routing, slot and lease ownership | Read-only children retain their behavior. Parent ceilings hold, excess parallelism and a second concurrent write are refused, and cancellation frees resources only after work has stopped. |

### Rollout

Slice 2 ships the confined shell behind an explicit setting, and the default stays today's approved host shell. Slice 3 makes confinement the default once the broker passes its review gate on macOS and Linux. Without this order, a release between the two slices would leave commands that need the network, such as package installs and `git fetch`, with no way to run.

### Fixtures

Start with fixture-only tests. On each supported platform, use a disposable workspace, home and temporary tree, fake credential markers, and local network fixtures. For positive controls, run `git status`, `git commit`, a one-test Python suite and `rg`. For a destructive-command policy fixture, use a spy handler and assert that it was never invoked. Separately verify that a confined process can read the test files, cannot read a synthetic credential, and cannot write outside its grant. Test allowed and denied connections, different scopes on concurrent calls, and descendant cleanup after success, timeout and cancellation. Report platform capability failures explicitly and record enough detail to reproduce performance measurements. Measure launch overhead once the production profile stabilizes, using the measurement method in the existing experiment.

## Improvements Wippen can test

### M3 acceptance

| Required behavior | Evidence |
| --- | --- |
| Directory grants hold at each entry point. | Run the same primary-root, read-only-root and private-temp fixtures through built-in file operations, shell descendants and a write-capable child on each supported backend. A control write succeeds in an authorized directory. All three entry points refuse the write in the read-only directory. A child with narrower grants retains them. |
| Only approved destinations are reachable. | On macOS and Linux, check an allowed endpoint, a second ungranted endpoint, denied direct traffic and an ungranted private service. A grant in one child does not authorize a sibling with a narrower scope. Run fixtures in disposable environments. |
| Security decisions can be explained after resume. | Link call, decision and result through the session log. Reopen a fixture after compaction and identify a read-only path, denied network destination, user refusal and launcher startup failure. A fresh outbound call in marked context still needs human approval. Test old log compatibility and keep synthetic secrets out of diagnostics. |

### Follow-up measurements

Count prompts and false denials on repeatable read/edit/test tasks before changing approval reuse. Measure policy evaluation and launch time independently of tool execution and time waiting for approval. The earlier single-host macOS experiment measured a median of 2.899 ms for direct `true` and 16.977 ms through Seatbelt, with 20 launches per variant. Repeat on the production profiles before considering a cache of immutable policy translations. Any cache must account for the policy revision, resolved roots, mode and backend. [Experiment and method](stage-3-experiments.md#results)

## Review record

On 2026-12-03 the author approved the permission and workspace rules, Git and harness metadata protection, allow/reject pre-tool hooks, one active workspace writer and the configurable child trial. The final decision approved offline tool execution and scoped destination grants through a mandatory broker. These decisions establish the starting point for implementation.

A review on the same day found that protecting all Git metadata, with no path outside the sandbox, would stop approved commits, and that a read allowlist was stricter than the upstream sandboxes and the M3 baseline require. It also found that an offline shell landing before the broker would leave network commands without a way to run. The author then changed three points. Within Git metadata, only hooks and configuration are protected. Reads are broad, with a default deny list for credential locations. Confinement stays behind a setting until the broker passes slice 3. Record subsequent changes in the [project decision record](plan.md#decision-record).
