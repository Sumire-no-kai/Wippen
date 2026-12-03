# Stage 3 sandbox and permission design

**Proposal for author review, 2026-12-03.** This design starts from Wippen master at `0582570`. The [project plan](plan.md#stages-and-milestones) records accepted decisions. This document proposes the execution architecture and first defaults. Its review questions belong to the author, and the implementation belongs in separate PRs. [Design issue](https://github.com/Sumire-no-kai/Wippen/issues/169)

## What the sandbox protects

Suppose Wippen reads a project and runs its test suite. The test runner can execute repository code, spawn more processes, read files, and open connections. The model decides which tool to request. Wippen decides whether to admit the request. The operating system limits the admitted process and its descendants. That separation is the reason a test command can run without giving everything it runs access to the user's home directory or the network.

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
| [`run_command`](../wippen/tools/shell_tool.py) | Launches the host shell, filters several environment variable suffixes, bounds output, and manages a process group. | Launch only through the selected sandbox backend. Keep output capture, cancellation, and the command's timeout here. |
| [`open_mcp_tools`](../wippen/tools/mcp_tools.py) | Starts eligible servers before discovery and keeps connections open for later calls. | Apply process policy before stdio startup and outbound policy before remote discovery or invocation. |
| [`SubagentTool`](../wippen/tools/subagents.py) | Creates a child log, supplies a read-only registry, shares budget, and limits concurrency. | Add inherited capability scopes, tree-wide slots, and a writer lease. |
| [CLI and REPL](../wippen/cli.py) · [REPL session](../wippen/repl/session.py) | Resolve settings and workspace grants, and present approval prompts. | Set the session ceiling and display decisions. Keep permission and platform logic out of the UI. |

## Proposed module responsibilities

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
    Preflight --> Hooks["Run separately authorized pre-tool hook"]
    Hooks --> Policy["Check final operation and resources"]
    Policy -->|ask| Human["Main session asks the user"]
    Human -->|eligible grant| Policy
    Policy -->|deny| Result["Paired tool result"]
    Policy -->|allow file operation| Files["Workspace-scoped file handler"]
    Policy -->|allow process| OS["Seatbelt or bubblewrap launcher"]
    OS -->|approved egress only| Broker["Session network broker"]
    Files --> Result
    OS --> Result
    Result --> Writer["Session writer records outcome"]
    Writer --> Adapter["Adapter returns result to the model"]
```

### Values that cross the boundary

| Value | What to check when reading the implementation |
| --- | --- |
| Tool proposal | Original call ID, capability name, arguments, and session ID. The result remains paired with this ID even if validation fails or an allowed hook produces new arguments. |
| Effective scope | Snapshot before admission. The user grants, workspace roots, protected resources, mode, parent ceiling, and provenance together determine what may run. Recheck relevant grants if scope changes while the approval prompt is open. |
| Approval request | Identifies the final operation, resolved resources, decision reason, and eligible grant duration. An approval authorizes that operation within its scope. |
| Launch specification and outcome | The launcher receives the admitted scope, never a guessed capability inferred from the model's command. The outcome reports the process result or an actionable failure and contributes to the existing tool timing. |

### Walkthrough of a normal call

1. The model asks to run a test in the current repository. The registry resolves the tool, validates the schema, and obtains the canonical working directory. The current workspace state, user policy, and any parent restrictions form one execution scope.
2. If the proposal already violates a hard boundary, stop this call before running a hook. An eligible pre-tool hook runs under its own authorized scope and may decline the attempt. Hook execution does not recurse through hooks. If a later hook version supports argument changes, validate the final arguments and decide permissions again. The prompt describes the final operation and its scope.
3. The policy detects that a shell command needs approval. The user approves one run. The grant covers the final command, canonical working directory, and current permission scope. A change to any of those inputs invalidates the grant. Any network permission is separate.
4. The launch backend admits only the workspace, the minimum runtime resources, and private temporary storage. The launcher starts the backend with structured process arguments. When shell semantics are needed, an explicit shell is an executable inside the confined process. Reuse the existing bounded output, timeout, and cancellation logic. The launcher owns process termination and verifies that the execution scope is closed before releasing any writer lease.
5. The batch writer records the decision and one terminal result with the tool call ID. The adapter sends that result back. A denied call also receives one paired result and never invokes its handler. An event labeled `tool.started` currently identifies a dispatched attempt, so a bare start event does not prove an OS process launched.

## Filesystem and process boundaries

Use a write ceiling and a read ceiling. For the first proposal, ordinary editing can write within the primary root and use private temporary storage. Make newly added roots read-only unless the user explicitly grants writes. This changes the current `WorkspaceRoot.read_only=False` default. Preserve recorded root flags when reading historical sessions, show them on resume, and apply the current session ceiling before authorizing new work. [Workspace root definition](../wippen/tools/workspace.py)

Keep credential files, including protected files inside the repository, outside both read and write scope. Protect harness state, policy configuration, session logs and repository metadata from writes by model-controlled tools. Include the Git metadata behind linked worktrees. For the first implementation protect the whole `.git` and `.wippen` trees from writes. Smoke-test read-only Git operations. Staging, committing and fetching refs update Git metadata and require a separately authorized Git write capability or the user's own terminal.

Both host-side file tools and the subprocess backend must enforce the same path grants. For overlapping roots, the read-only restriction wins. Canonical paths and aliases of protected paths belong to the same restriction. Resolve and revalidate again at use or open the resource relative to an already authorized directory handle when necessary. Add a regression for a target that changes between approval and use. Document guaranteed file-content denials separately from platform-specific metadata behavior.

| Backend | Initial implementation | Qualification |
| --- | --- | --- |
| macOS Seatbelt | Translate the resolved scope into filesystem, process and network sections. Keep the base allowances as small as common developer tools permit. Enforce private temporary storage and protected-path restrictions. | The experiment exercised a deliberately narrower profile on one macOS build. Its Git commit used writable Git metadata. It did not validate hostnames or all production toolchains. Qualify the launcher and runtime allowances on each supported OS range. [Experiment](stage-3-experiments.md#results) |
| Linux bubblewrap | Construct the filesystem view from explicitly admitted runtime mounts and workspace grants. Use read-only mounts where applicable and an isolated network namespace. Own the execution lifecycle and verify descendant cleanup. | Probe actual availability of bubblewrap and required kernel features. Verify each supported target, including WSL if claimed. Keep process execution unavailable when enforcement cannot be established. [bubblewrap design and limitations](https://github.com/containers/bubblewrap/blob/10041dc38b56305317862a0f69d61f8f2113f774/README.md#sandboxing) |

Construct the child environment from the small set required for the supported shell and toolchain. Give the child a private `HOME` and temporary tree where compatible. Keep provider credentials in the trusted model client, and keep the user's secret files and agent sockets outside the admitted resources. Start with no inherited credential environment variables. Workflows that need a user credential can be reviewed as explicit tool-scoped grants or a mediated operation after the baseline works. Log approved names or credential references only where needed, with their values excluded. Backend failures and unsupported operation errors should be actionable and return through the ordinary tool result path. Keep platform fallback eligibility separate from the user's tool approvals.

On native Windows the plan has no selected backend. Report confined process execution as unavailable there until a backend is qualified. Users can still use eligible host-side file operations within their enforced scope. Treat WSL as a separate Linux qualification target, including workspace mounts. A successful Python installation or a passing macOS experiment is insufficient evidence for a Windows sandbox claim.

## Outbound network

Build the offline shell first and keep the broker as an explicit capability. Once the broker is available, permit a subprocess to reach only the managed endpoint assigned to its execution scope. On macOS this requires a verified rule for the managed local endpoint. On Linux this requires a narrow bridge from the isolated namespace to the broker. Validate the concrete transport on each platform before enabling it. Setting proxy environment variables is configuration for cooperative clients. The OS boundary is what makes the proxy mandatory. The macOS experiment measured a numeric loopback-port allowance and did not observe hostname enforcement. [Mac experiment](stage-3-experiments.md#comparison-with-the-pinned-upstream-policy) · [Claude Code sandbox network design, checked 2026-12-03](https://code.claude.com/docs/en/sandboxing#network-isolation)

The broker checks the normalized intended destination and port against the scope allowed for that request. It resolves destinations in the trusted layer and blocks address classes outside policy. Recheck redirects or new connection targets when observable. Prefer exact hostnames and explicit ports for the first version. HTTPS tunneling can authorize the requested destination host and connection. Its opaque payload does not provide path-level guarantees without a different transport design. Keep that limitation visible in documentation and acceptance tests.

Model API calls made by the trusted harness use their configured provider connection. Model-controlled egress is a separate boundary. A local MCP subprocess is subject to the same launch restrictions as shell or hooks. A remote MCP connection is outbound and needs an approved destination before discovery because discovery already transmits data. That check controls the connection Wippen makes. Document a remote worker's responsibilities separately from the protections Wippen enforces locally.

Bind each broker endpoint or authenticated channel to the scope the launcher admitted. Two simultaneous children with different grants must only reach their own destinations. Connect to an address validated by the broker and close the route and live connections when the grant expires. If a long-lived MCP server cannot adopt a narrower scope on a session switch, close it and start a compatible instance before dispatching. An active connection is never evidence of permission for the next call.

## Hooks, provenance and audit

- **Hooks.** Begin with named lifecycle events and a simple accept or reject result for pre-tool hooks. Configured project hooks run only after explicit trust and receive neither a broader process scope nor secrets by default. Treat output as data. Post-tool hooks cannot grant permissions or trigger an unbounded tool loop. Add argument rewriting later if the author approves it. Check rewrites after transformation and before either approval or execution.
- **Provenance.** Carry a minimal, durable marker when a marked external result enters the model-visible context. Preserve it through compaction, resume, child input and returned child results. A marked context requires a human approval for outbound tool use even if the destination is normally allowed. The original model request channel continues to follow its existing provider policy. The marker changes subsequent tool decisions without altering conversation messages already sent to a provider.
- **Audit.** Keep one writer per session. Use the existing call ID and approval/result flow. Keep denial and backend failures on the existing tool-result path and preserve the five run stop conditions. Candidates for audit fields include operation, decision source, rule or policy revision, applicable scope, and a safe failure category. Record enough to distinguish policy denial, approval refusal, sandbox startup failure, and a process failure where the backend reports that distinction. Exclude key values, authentication headers, environment dumps and URL credentials. Preserve existing historical events. Update [the event contract](session-format.md) before introducing new event names or replay fields. Apply the existing log version rule only when old readers would restore the wrong state. Approval grants must still be asked again after resume.

## Comparison with existing harnesses

Consider the same task in each design. A developer asks the agent to read the repository and run its tests. A dependency is missing, so the agent proposes fetching it over HTTPS. Three details determine the outcome: who approves the request, what confines the test process, and who controls the destination. The table describes specific execution paths. Source snapshots are pinned where available. Product documentation was checked on 2026-12-03.

| Harness and scope | What admits and confines the command | Where the network decision lives | What Wippen can use |
| --- | --- | --- | --- |
| **Wippen, proposed** | A session policy checks the final action and resources. Built-in file handlers enforce path grants at use. A platform launcher confines shell, hooks and local MCP processes, including their descendants. | The offline profile denies network access. The connected profile permits only the broker endpoint. The broker checks the destination against the approved scope. | Approving the tests leaves the install as a distinct request. The user can see which directory and destination the second request needs. |
| **Codex**, platform manager and managed command execution | A common permission model feeds a platform-specific launcher. macOS selects Seatbelt. The Linux execution path constructs a bubblewrap invocation and applies additional restrictions. Approval policy separately controls when the user is asked. | Default local workspace-write restricts command network access. Enabling command networking grants connectivity. Domain enforcement additionally requires the managed proxy feature. This proxy covers sandboxed commands and descendants. MCP and model API connections use separate controls. | Pass an explicit scope to the backend. Keep a user's approval separate from the OS resources the process receives. [Platform manager](https://github.com/openai/codex/blob/badc482b81637799e6e333d295c6fbfcb49e6407/codex-rs/sandboxing/src/manager.rs#L47-L60) · [Linux launcher](https://github.com/openai/codex/blob/badc482b81637799e6e333d295c6fbfcb49e6407/codex-rs/linux-sandbox/src/linux_run_main.rs#L202-L435) · [Proxy configuration](https://github.com/openai/codex/blob/badc482b81637799e6e333d295c6fbfcb49e6407/codex-rs/network-proxy/src/config.rs#L39-L73) · [Approval guide](https://learn.chatgpt.com/docs/agent-approvals-security) |
| **OpenCode V2**, local shell | Ordered action/resource rules produce allow, ask or deny. The last matching rule wins. The local shell described at this revision runs with the host user's authority, including after command and path checks. | Tool rules can match a URL for a fetch tool. An approved local shell process has the host's network authority. Remote targets have a different launch path. | Borrow the readable action/resource vocabulary and show the matched rule in the prompt. Enforce the resource ceiling independently of the shell text. [Rule evaluator](https://github.com/anomalyco/opencode/blob/d4cdd4562fe0db6a92011ee8f29037a2eb68437c/packages/core/src/permission/policy.ts#L31-L85) · [Local-shell boundary](https://github.com/anomalyco/opencode/blob/d4cdd4562fe0db6a92011ee8f29037a2eb68437c/services/site/src/docs/content/permissions.mdx#L180-L195) |
| **Claude Code**, documented Bash path and its open-source sandbox runtime | Product rules admit the Bash operation. The runtime applies filesystem restrictions and configures OS-level access to the proxy. The Linux path uses an isolated network namespace and the macOS profile permits the configured local endpoint. | With Bash sandboxing enabled, the host-side proxy evaluates hostnames. In manual mode an unknown host prompts while the connection waits. Strict allowlist mode refuses unlisted hosts. The default HTTPS tunnel leaves the payload encrypted. | Use the same split for HTTPS Git and package clients. Show an actionable error when a client needs a transport the broker does not support. [Open runtime](https://github.com/anthropic-experimental/sandbox-runtime/blob/0bbebed0aa9a8e628dc4df8bc30293550a1988eb/README.md#L115-L132) · [Product network contract](https://code.claude.com/docs/en/sandboxing#network-isolation) |
| **Gemini CLI**, documented sandbox profiles | The CLI supports a Seatbelt profile on macOS and container configurations such as Docker or Podman. When Seatbelt is selected, its documented default profile restricts writes and permits broad reads. | The default Seatbelt profile permits general outbound connections. Its proxied counterpart confines outbound TCP to the local proxy. Container use has separate installation and runtime prerequisites. | Name each profile's read, write and network guarantees in the UI and diagnostics. Tell the user which backend is active and which operations are unavailable on this host. [Open profile](https://github.com/google-gemini/gemini-cli/blob/60f8082b14ffa7f10b608270232f3f57b5abbec8/packages/cli/src/utils/sandbox-macos-permissive-open.sb#L138-L142) · [Proxied profile](https://github.com/google-gemini/gemini-cli/blob/60f8082b14ffa7f10b608270232f3f57b5abbec8/packages/cli/src/utils/sandbox-macos-permissive-proxied.sb#L139-L145) · [Profile defaults](https://geminicli.com/docs/cli/sandbox/) |

The [upstream research notes](stage-3-research.md) trace the individual permission evaluators, shell environments, hooks and provenance evidence. Product support for a setting and enforcement on a user's particular OS are separate claims. The [local macOS experiment](stage-3-experiments.md#results) is the starting point for testing Wippen's own backend.

### How upstream evidence informs the first release

| Decision | Upstream behavior | Wippen choice and how to check it |
| --- | --- | --- |
| Permission rules | OpenCode V2 matches actions and resources in order. Its last matching rule wins. | Keep the readable action/resource/effect vocabulary. A hard boundary or explicit deny takes priority in Wippen. Check that a broad workspace grant still leaves a nested read-only directory protected. [OpenCode rules](https://github.com/anomalyco/opencode/blob/d4cdd4562fe0db6a92011ee8f29037a2eb68437c/services/site/src/docs/content/permissions.mdx#L16-L59) |
| Repository metadata | Codex protects the root's Git metadata and the directory named by a worktree pointer. Claude Code documents a finer split for linked worktrees, permitting index and ref updates while protecting hooks and configuration. | Begin with all Git metadata and Wippen policy/state protected from writes. Test both a regular checkout and a linked worktree. A future opt-in commit operation needs its own authorization. [Codex protected paths](https://learn.chatgpt.com/docs/agent-approvals-security#protected-paths-in-writable-roots) · [Claude Code protected paths](https://code.claude.com/docs/en/sandboxing#protected-paths) |
| Pre-tool hooks | Codex can take updated input from pre-tool hooks. OpenCode prepares permissions for the final shell invocation after its hook. | The first hook can allow or reject. Test that a rejection prevents dispatch and that approval describes the original validated arguments. Future rewriting would require fresh validation and approval of the final arguments. [Codex hook result](https://github.com/openai/codex/blob/badc482b81637799e6e333d295c6fbfcb49e6407/codex-rs/hooks/src/events/pre_tool_use.rs#L135-L150) · [OpenCode shell preparation](https://github.com/anomalyco/opencode/blob/d4cdd4562fe0db6a92011ee8f29037a2eb68437c/packages/core/src/tool/plugin/shell.ts#L330-L374) |
| Concurrent writes | Codex documents independent chats in Git worktrees. Claude Code offers an isolated worktree to a subagent. These are examples of separating checkouts for parallel work. | The first release permits one active workspace writer across the tree, including the parent. Independent readers can use the other slots. Verify the writer lease is released after all writes and descendant processes finish. Revisit parallel writers with isolation and cancellation evidence. [Codex worktrees](https://developers.openai.com/codex/app/worktrees) · [Subagent worktrees](https://code.claude.com/docs/en/sub-agents) |

### Additional practices to revisit during implementation

These candidates point to decisions in the implementation handoff. Each has an observable check. Sources were checked on 2026-12-03.

| Practice | Where Wippen could use it and what to verify |
| --- | --- |
| Display the active backend, scope and missing prerequisites. | In the offline shell slice, explain which directories are writable and why execution is unavailable on a particular machine. Run one harmless allow/deny fixture through the real launcher without a model call. [Sandbox diagnostics](https://code.claude.com/docs/en/sandboxing) |
| Separate reading a project from trusting its configuration. | In the hook slice, verify that opening an additional reference checkout for reading leaves its executable hooks inactive. If a trusted hook definition changes, review the new definition before running it. [Trusted workspace settings](https://geminicli.com/docs/cli/trusted-folders/) · [Hook trust](https://learn.chatgpt.com/docs/hooks) |
| Review the final tool arguments and limit remembered approvals. | If a hook changes the working directory, repeat admission against that directory. For a shell command whose effects cannot be classified, show the complete request and avoid issuing a reusable pattern. [Shell permission checks](https://github.com/anomalyco/opencode/blob/d4cdd4562fe0db6a92011ee8f29037a2eb68437c/packages/core/src/tool/plugin/shell.ts#L330-L374) · [Approval choices](https://opencode.ai/docs/permissions/) |
| Construct child environments explicitly. | In the launcher slice, exercise the supported toolchain with a minimal environment. Use a synthetic secret under an arbitrary name to verify credentials stay out of the child even when a name filter would miss them. [Environment construction](https://github.com/openai/codex/blob/badc482b81637799e6e333d295c6fbfcb49e6407/codex-rs/protocol/src/shell_environment.rs#L116-L180) |
| Give the model a bounded preview of long tool output. | If full-output retention becomes necessary, scope stored output to the owning session, apply size and retention limits, and enforce the same read policy on later access. [Capture and cleanup](https://github.com/anomalyco/opencode/blob/d4cdd4562fe0db6a92011ee8f29037a2eb68437c/packages/core/src/shell/capture.ts#L25-L68) |

## Improvements Wippen can test

Wippen already controls the built-in file handlers, the tool scheduler and the session log. These make the following improvements feasible without changing provider adapters. They are engineering targets. A comparison of product performance or containment would require running the same fixtures on each implementation.

| Priority | Improvement and existing starting point | How to tell it works |
| --- | --- | --- |
| 1 | **Consistent directory grants.** Give the file tools, shell and a restricted child the same view of the primary checkout, a nested read-only root and private temporary storage. Start at `Workspace.resolve` and the shell launcher. | Run one table of expected outcomes through each applicable entry point on both OS backends. A harmless write in the primary root succeeds. The same write in the read-only root fails across all paths, including descendants. Record false denials on ordinary project commands. |
| 2 | **Explain a denial after resume.** Use the existing append-only session writer to link call, effective rule, approval source and result. Preserve the provenance marker for future decisions. | Reopen a fixture session after compaction. The reader can explain the earlier refusal and the next outbound call still requires a fresh human decision. Historical logs restore under the event compatibility contract. A synthetic credential stays out of displayed and recorded diagnostics. |
| 3 | **Reduce repeat prompts within an unchanged scope.** Show the resource, reason and duration once. Offer bounded reuse only for eligible operations. Use the existing approval path and serialize UI prompts from concurrent calls. | Compare prompt counts on identical read/edit/test tasks. A narrower or changed root, different destination, changed policy, resume or mandatory human decision cannot silently reuse a grant. Count false denials as well as prompts saved. |
| 4 | **Measure startup before adding a cache.** Time policy evaluation, process launch and execution separately from time spent waiting for a person. | The earlier single-host experiment measured 20 launches per variant: median direct `true` 2.899 ms, Seatbelt 16.977 ms. Repeat on production profiles on each OS, reporting method, median and tail. Consider caching only immutable policy translation if it accounts for material overhead. Bind any cache to the policy revision, resolved roots, backend and mode. [Measurement](stage-3-experiments.md#results) |

**M3 acceptance.** The author accepted rows 1 and 2 on 2026-12-03. For row 1, compare operations for which each actor has the same grant. A read-only child retains its narrower grant even when the parent can write. Exercise built-in edits, a sandboxed shell and a write-capable child against the same read-only directory. For row 2, reopen the session and identify a read-only path refusal, a denied network destination, a user refusal and a launcher startup failure from their respective records. Replaying these records must never grant permission for a new call. Rows 3 and 4 remain experiments. The broker and Linux launcher introduce new platform work. Neither cross-platform parity nor lower prompt counts are established by the design alone.

## Decisions for the author

### A. Permission rules and default modes

**Background.** Today Wippen approves side effects by tool call, and `Workspace` restricts built-in file paths. Until the platform launcher is in place, approval to run a shell command grants the child the host user's permissions. The design needs separate choices for which actions deserve a prompt and which resources the sandbox actually exposes. [Current shell boundary](../wippen/tools/shell_tool.py)

| Point to choose | Alternative | Recommended first behavior |
| --- | --- | --- |
| Rule format | Match strings or arbitrary regular expressions. | Use structured JSON rules keyed by action and resource. Match resolved workspace-relative paths for file tools. Match optional structured command signatures only after their semantics can be verified. A shell string by itself is never proof of its filesystem or network effects. |
| Rule precedence | Last matching rule wins. A later entry can make a file more permissive. | Apply hard restrictions first, then explicit deny, mandatory human approval, ordinary ask, allow, and finally mode defaults. An explicit deny never becomes an ask. Every affected resource must fit the allowed scope. A project policy can narrow user permissions. A remembered grant never overrides a deny or a changed scope. |
| Default mode | Prompt for every read and write, or auto-approve routine edits. | Allow ordinary reads within scope, ask before edits and shell commands, and retain existing explicit consent for directory grants. Expose auto-accept edits as a separate mode for writes within the same workspace ceiling. Shell commands still ask unless a recognized policy says otherwise. |
| Plan mode | Let Wippen write a designated plan file, or allow reads only. | Start with read-only project roots and no privileged shell action. Let the system use private temporary storage as needed. Add a designated plan-file exception later if composing plans in chat proves awkward. |
| Unattended use | Apply `--yes` to every type of ask, or keep all safety-sensitive approvals interactive. | Preserve `--yes` for eligible ordinary tool approvals inside the active sandbox. Require actual human consent for protected or provenance-sensitive actions that policy permits with confirmation. In unattended runs, fail those calls closed. |

**Trade-off.** Default prompts make ownership explicit, but can make frequent edits noisy. The separate edit mode keeps that choice reversible. Strict metadata protection makes Git writes inconvenient in the first release while reducing the risk of silently changing the repository's own behavior. The first PR needs the default modes, rule precedence, and path ceilings. Fine-grained shell rule matching can wait.

**Accepted on 2026-12-03.** Hard boundaries and explicit denials take priority. Default mode permits ordinary reads in scope and asks before edits and shell commands. Auto-accept edits is a separate mode. Newly added roots start read-only. Plan mode leaves project files read-only. Unattended `--yes` settles only eligible ordinary approvals.

**Also accepted.** Use structured JSON rules for action, resource and effect. Match a directory and its descendants on canonical paths with the stricter overlapping grant prevailing. Ask about the complete shell invocation by default. Defer complex shell patterns and regular expressions. Protect the whole Git metadata tree, including linked worktrees, and Wippen configuration and logs from tool writes.

**How to read approval settings.** For a command, specify the filesystem and network scope, when a prompt is required, and who decides an eligible request. The same workspace sandbox can send a request to a human or an automatic reviewer. In the local reference CLI, `--approve-for-me` selects workspace-write with automatic review. Full access permits commands to use the OS account's filesystem and network access. A non-interactive sandbox can instead return a refusal for actions requiring approval. Wippen's `--yes` expresses the user's advance consent within its documented scope. Automatic risk review and a full-access preset are comparison points. [Approval combinations](https://learn.chatgpt.com/docs/agent-approvals-security#common-sandbox-and-approval-combinations) · [Automatic review](https://learn.chatgpt.com/docs/sandboxing/auto-review)

### B. Where network policy is enforced

**Background.** A command that runs tests may be completely local, while installing Python dependencies or fetching Git history needs outbound connections. A filesystem policy cannot identify the destination of those connections. An application proxy can check destinations, while only OS enforcement can require a subprocess to use that route. [Network experiments](stage-3-experiments.md#comparison-with-the-pinned-upstream-policy)

| Option | User-visible consequences | Recommendation |
| --- | --- | --- |
| Keep shell traffic off. | Local tests work. Dependency installation and remote Git operations require a separate user action. | Start here while qualifying both platform launchers. |
| Offer brokered HTTP and HTTPS with exact host and port rules. | Supported clients can use permitted package indexes or Git remotes. Additional destinations can prompt. Raw protocols and clients that cannot use the broker remain unavailable. | Adopt for the M3 network milestone after demonstrating that direct traffic is blocked. |
| Give commands unrestricted network access after a generic approval. | More commands work without configuration. The user cannot verify which destinations that command and its descendants will reach. | Keep outside the proposed stage 3 design. |

**Trade-off.** Keep network off by default. Let explicit user configuration provide a session ceiling, while approvals can admit a concrete destination for one call or a bounded session scope within that ceiling. Prefer narrowly scoped rules for a package registry over approving broad egress. When an unattended job requires network, provide its allowed hosts up front. Platform and client compatibility are real test gates.

**Recommendation for author review.** Start offline. Enable HTTP(S) for tool processes only when the launcher can reach the broker and direct connections are blocked. If that guarantee is unavailable, report the missing capability and keep execution offline. Match exact host and port. For eligible new destinations, present the tool, working directory and destination with three choices: deny, allow for this invocation, or remember within the current session and scope. Default to one invocation. On resume, ask again. Require an explicit endpoint grant for local or private services. Enforce mandatory human approvals even when a destination has a reusable grant. An unattended run can use destinations configured in advance within its ceiling.

The broker can pause the pending connection for an approval while the process remains confined. Avoid rerunning an install merely to grant its download connection, since it may already have changed the environment. The acceptance fixture should record one command invocation, refuse direct egress, permit a granted endpoint and check each additional destination independently. Host approval covers a connection to the service. Encrypted payloads can include uploads as well as downloads.

**Decision requested.** Confirm the proposed network boundary and the one-call or opt-in session grant. Start with an HTTPS Git ref query (`git ls-remote`) and a package install into a disposable writable environment. Approving the Git destination alone still leaves the project's protected Git metadata read-only.

### C. Child-agent defaults

**Background.** The existing read-only child capability defaults to two slots per parent and shares budget with the parent. A writing child adds a coordination problem. Sharing writable roots can produce conflicting edits even when both agents are properly sandboxed. Nested agents also need one tree-wide concurrency budget so that adding depth does not multiply the number of active tasks. [Current subagent code](../wippen/tools/subagents.py)

**Upstream comparison, checked 2026-12-03.** Claude Code documents three child layers by default and at least 20 concurrent agents in ordinary sessions, with configurable limits. Its Agent tool can refuse a new spawn at capacity. The docs distinguish this from total delegations over the lifetime of a session and list exceptions for other execution paths. Codex exposes a configurable limit on concurrently open child threads excluding the primary thread. OpenCode documents a default nesting depth of one and background child reports. These metrics count different things, so copying a number alone gives little guidance for Wippen. [Claude Code limits](https://code.claude.com/docs/en/sub-agents#concurrent-subagent-limit) · [Claude Code nesting](https://code.claude.com/docs/en/sub-agents#let-subagents-spawn-their-own-subagents) · [Codex configuration](https://developers.openai.com/codex/config-reference/#agentsmax_concurrent_threads_per_session) · [OpenCode subagent tool](https://opencode.ai/docs/tools/#subagent)

| Setting | Options considered | Stage 3 design |
| --- | --- | --- |
| Nesting depth | Direct children only, or allow children to create their own children. | Configurable, initially try depth `2`. The main session is depth zero, so a delegated reviewer can ask a verifier for help. |
| Active child slots | One serial child, two concurrent children, or a larger tree-wide limit. | Try six active children across the root session tree, with a user-configurable positive limit. Count all running descendants and release each slot on completion. The primary session consumes no child slot. Successive delegations can reuse slots for the life of the session. |
| Writers | One writer for the whole tree, or several writers with disjoint workspace grants. | Start with one writer for the whole tree, including overlapping parent writes. Add disjoint-root parallel writes after containment and cancellation tests. |
| Approval routing | Let a child prompt or automatically approve its own requests, or send decisions to the main session. | Route eligible requests to the main session, as already decided. Return a refusal if nobody can answer. |

**Trade-off.** Six slots let a parent dispatch six independent reviews at once. A nested call shares that same pool. When capacity is exhausted, return a capacity result immediately so a parent holding a slot can finish without waiting for a descendant. The shared token and cost budgets still govern admission. One writer avoids overlapping edits while cancellation and resource ownership are proven. A child receives the intersection of inherited grants and its own request, including workspace, tools, network and budget. Hold its writer lease until its process and affected writes finish. Parent limits and cancellation still apply.

**Author decision, 2026-12-03.** Make both limits user-configurable. Start the stage 3 trial with six concurrent descendants across the session tree and a maximum depth of two below the primary session.

**Measurement and future expansion.** Compare two and six slots on the same read-heavy review task with depth held constant. Record elapsed time, peak active children, token cost, peak memory and provider throttling. Validate nested cancellation, budget settlement and a saturated tree with no stuck parents. Exercise at least one configuration above each trial value with an offline fixture so the scheduler and depth checks follow the settings. Reuse these checks when expanding either limit. Choose the shipped defaults from the measurements. The approved single workspace writer includes the primary session and can coexist with parallel readers.

## Implementation handoff

Implement one reviewable change at a time. Each PR should say which part of the call chain it changes, update the corresponding document when a contract changes, and carry its own fixture tests.

| Slice | Start here | Review gate |
| --- | --- | --- |
| 1. Policy contract and file scope | `ToolRegistry.execute`, `Workspace.resolve`, config and tool batch tests | Permission table approved. Deterministic policy tests cover priority, read-only roots, canonical paths, and non-interactive denial. File checks are reapplied at use. |
| 2. Offline sandbox for shell | `shell_tool.run_command` and two platform backends | Positive workspace and temporary writes. Negative protected-path, outside-root, credential-file and network fixtures. Launch with a minimal child environment. Verify cleanup, timeouts, and refusal when enforcement cannot start. |
| 3. Managed outbound and transport integration | Broker lifecycle, credential grants, MCP connection startup | Only managed destinations reachable in the supported configuration. Unsupported transports fail clearly. Synthetic credentials absent from tool environments and logs. |
| 4. Hooks, provenance and audit | Registry validation, batch writer, compaction/resume replay, and MCP or hook inputs | Hooks cannot widen authorization. A marked result still requires human approval after resume, compaction or child handoff. Every admitted or denied call keeps its original ID and exactly one terminal result. |
| 5. Child execution | `SubagentTool`, parent approval routing, slot and lease ownership | Read-only children retain their behavior. Parent ceilings hold, excess parallelism and overlapping writes are refused, and cancellation frees resources only after work has stopped. |

Start with fixture-only tests. On each supported platform, use a disposable workspace, home and temporary tree, fake credential markers, and local network fixtures. For positive controls, run `git status`, a one-test Python suite and `rg`. For a destructive-command policy fixture, use a spy handler and assert that it was never invoked. Separately verify that a confined process can read the test files, cannot read a synthetic credential, and cannot write outside its grant. Test allowed and denied connections, different scopes on concurrent calls, and descendant cleanup after success, timeout and cancellation. Report platform capability failures explicitly and record enough detail to reproduce performance measurements. Measure launch overhead once the production profile stabilizes, using the measurement method in the existing experiment.

## Review record

Append a dated review entry when the author accepts or changes a proposal. Record the affected section, the accepted value, the reason, and the implementing PR. Keep findings and measurements with the related research or experiment, and update the [project decision record](plan.md#decision-record) after approval.

- **2026-12-03** · Initial proposal prepared for review. Decisions A–C were presented for review.

- **2026-12-03** · Author accepted the two M3 checks and the default permission behavior in A. Network design, remaining rule details, and child limits remain under review. The revised child proposal supports configurable parallelism and nesting.
- **2026-12-03** · Author approved configurable tree-wide concurrency and nesting depth and the initial six-slot, depth-two trial. Revisit the release defaults after the trial.
- **2026-12-03** · Author accepted JSON action/resource/effect rules with canonical directory matching, write protection for Git and harness metadata, allow/reject pre-tool hooks and one workspace writer across the tree. The network proposal awaits author approval.
