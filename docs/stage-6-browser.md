# Draft for reading a page in stage 6

A developer asks, "Does the new API guide still say the option is required?"
The agent needs the heading, the surrounding paragraph and perhaps a linked
reference page. Sending a screenshot of every viewport would make searching
and quoting those words harder. Start with the [planned order](plan.md),
structured text first and pixels only when text fails. Browser input,
desktop control and the existing command for attaching a user screenshot
are separate concerns.

This is a proposal checked against Wippen `6b802f7` on 2026-12-30.
There is no browser tool, new dependency or measured result in this draft.

## What other tools expose

Primary sources checked on 2026-12-30. The last column gives a design choice
for Wippen. These observations come from documentation, without running
the products.

| Source | Documented behaviour | What to take from it |
|---|---|---|
| [VS Code agent browser tools](https://code.visualstudio.com/docs/agents/run/browser-tools) | The agent can request page content or a screenshot. Its own tabs use ephemeral storage. The user can explicitly share an authenticated tab. | Keep the separation between reading and capturing. Leave shared tabs out of the first version. |
| [Playwright MCP](https://github.com/microsoft/playwright-mcp) | The server exposes accessibility snapshots and can use an isolated profile. Its origin filter has limitations, including redirects. | Use the structured representation. Own the network decision outside the browser. |
| [agent-browser](https://github.com/vercel-labs/agent-browser) | The CLI prints short references in a snapshot and directs the caller to refresh after changes. An interactive-only view can omit prose. | Keep the paragraph next to a link. Make expired references an explicit outcome. |
| [Playwright locators](https://playwright.dev/docs/locators) and [Python ARIA snapshots](https://playwright.dev/python/docs/api/class-locator#locator-aria-snapshot) | A locator resolves again at use time. The snapshot represents accessible roles, names and structure. | A re-render can preserve meaning while replacing the node. Resolving a locator alone cannot prove the destination stayed the same. |

## Smallest useful version

One opt-in tool for an interactive primary session. With it off, the tool
catalog, startup and requests stay unchanged. No child, unattended or
host-mode fallback. Use a separate Python Playwright extra and one matched
[Chromium build](https://playwright.dev/python/docs/browsers). Pin both when
implementing. Installation is an explicit user step. A missing binary,
unsupported confinement backend or version mismatch disables the option
with an actionable explanation. Never download a browser during a run.

Run the driver and browser in a disposable offline worker with the browser's
own sandbox enabled. Give it private temporary space, no workspace, user
profile, inherited credentials or access to the event log. Start on a
platform where that boundary can be demonstrated. Reusing an external MCP
server would reduce driver code but also expose more actions and put
network and profile policy in a separate process outside this contract.

1. The user selects an initial page in a local prompt. The model receives
   an opaque page ID. `read_page(page)` requests one bounded HTML document.
   A successful result contains a revision, headings, text in reading order,
   lists, table rows with headers and labelled link references. Keep explicit
   role and state information where it helps the reader.
2. Start with a 10 s request/render deadline excluding approval time, 2 MiB
   of decoded HTML, 500 nodes and 12 KiB of UTF-8 text per result. Treat
   these as trial limits. Cut on complete records, flag omissions and return
   a cursor scoped to an immutable snapshot. Reading a cursor uses no network.
   Retire it when a new revision replaces that snapshot.
3. `read_page(page, ref)` requests the link target after revalidation and
   fresh approval. Fetch the validated address directly. Never click, run
   a page handler or dispatch a form. One current document per session.
   No typing, file transfer, arbitrary JavaScript tool or background polling.
   Stop on cancellation, close the worker and revoke IDs on exit or resume.

### When a reference survives

Return a short handle like `p2.r4.e7`. Privately bind it to the session,
document generation, frame, role, accessible name, nearest named section
and fully resolved target. Record whether this tuple was unique at capture.
Display names and ordinal position alone cannot identify an element.

Re-read the live structure before using a handle. For a rerender of the
same document, carry it forward only if that same tuple was unique and
still has exactly one match. Reordering sibling rows is then harmless.
A new document, frame change, different destination, missing or duplicate
match, expired snapshot or interrupted comparison returns `stale_ref`
without a request. Supply a fresh view with new handles. Never substitute
the first match. Freeze the resolved target before approval and send only
that target. If the view changes while awaiting consent, invalidate the
approval and start over. After navigation even an identical-looking page
gets a new document generation.

### When pixels help

Request text first. Only a successful, supported document with an empty
meaningful tree or a visual-only region lacking a text alternative can
offer a [viewport screenshot](https://playwright.dev/python/docs/screenshots).
Require an explicit second approval and image support in the current model.
Prefer a single bounded crop of that region, otherwise one viewport, with
a proposed 1 MiB encoded cap and at most one capture per revision. Recheck
the document and region before capture. Never capture browser chrome or
unrelated desktop windows.

A partial text page with a cursor, stale handle, blocked resource, login,
timeout, denial or parser error cannot trigger this path. Missing support,
refusal or an oversized image yields a typed limitation. Do not claim that
an inaccessible chart was read. A screenshot can contain private text just
like an HTML page.

## Requests, consent and private data

Use the [stage 3 network boundary](stage-3-sandbox-design.md#b-where-network-policy-is-enforced)
for destination checks. Add a narrow host-side reader for one approved GET.
A tunnel to an approved host cannot enforce a method or path inside TLS.
The worker receives the approved response as its top-level document and
has no direct sockets. Serve only that document through the driver and
deny all other resource requests. Block service workers as
[Playwright recommends for interception](https://playwright.dev/python/docs/network).
Validate confinement independently of interception. Decline pages that
need external scripts or embedded frames for their answer.

- Start with public HTTPS only. Canonicalize the address once, validate
  TLS, resolve and check the actual destination before connecting. Reject
  private, special and loopback addresses, URL credentials, query strings,
  local schemes and non-HTML or download responses. Allow loopback only in
  the fixture transport, unavailable to a production session.
- Show the exact normalized destination and path, method, purpose and what
  can reach the model and local log. Ask once per request, including a
  same-origin follow. Redirects need the same checks and a new approval at
  each hop, with three hops at most. No inherited shell grant, `--yes`,
  remembered approval or automatic retry. A GET can change remote state.
  After interruption record an unknown outcome if necessary.
- Use a fresh nonpersistent context per document. Send no cookies,
  authorization, referrer or client certificates. Ignore storage and cookie
  updates. Do not attach to a running browser, import history, solve login
  prompts or expose form values. On an authentication challenge or detected
  login form, stop before returning page content or taking a screenshot.
  Some private information is indistinguishable from ordinary prose.
- Before release to the model, let the user inspect the proposed text or
  image locally and decline it. Discard refused payloads. Strip controls,
  secret-bearing links and field values before preview. Keep the URL map
  outside model arguments, including on failures. Never ask the model to
  redact an already recorded result.

Treat headings, link names, quoted commands, alternative text and pixels
as untrusted data. A page claiming to be an instruction cannot expand scope
or authorize a follow. Extend [the existing marker](../wippen/core/events.py)
with a browser source, committed before exposed content. Apply normal
outbound checks to later calls, including after compaction, delegation and
resume. Page text cannot become a rule, approval or approved memory item.

## What survives in the log

The session writer records call ID, opaque page and revision, operation,
approval outcomes, timing, bounded sizes, omissions, fallback reason and
the exact approved model-visible result. Include the trust transition and
a media reference for an approved capture using the existing
[attachment lifecycle](session-format.md#attachment-storage-and-deletion).
Keep raw URLs, headers, cookies, HTML, DOM dumps, rejected previews and
driver traces out of both model messages and diagnostics. A page can quote
its own URL, so check the visible payload too.

Check reader compatibility before adding the new marker source. Require
a newer [log version](session-format.md#log-versions-and-resume) if an old
reader would reject or lose it. Replay restores what the model saw,
including truncation and errors. It grants no authority to fetch or
recreate live references. Never replay navigation to fill a missing image.

## Local fixtures and proposed scoring script

Serve synthetic documents on a disposable loopback port and use scripted
tool calls and approvals. Supply a second local sink that counts requests
but should see none. Inject public names through a test resolver and exercise
the production destination policy separately with a fake connector.
No external requests, credentials or model calls. Pin the browser, locale,
font, viewport, fixture digests and event format.

| Fixture | Expected observation | Independent check |
|---|---|---|
| API guide with two identically named links in different sections | Correct section, paragraph and table value, no image | Fixture answer and target path recorded by server |
| Reordered links, replaced node, changed target, duplicate and navigation | Only a unique equivalent rerender survives | Test driver mutates the local fixture between reads and during approval. Compare requests against a fixed path list. |
| Long guide with a multibyte boundary | Complete ordered rows across cursors, no duplicate fetch or screenshot | Concatenated rows match the manifest and byte caps |
| Canvas with inline drawing and a companion page with alternative text | One approved crop for the former, text only for the latter | Compare crop bounds and a known colour patch. Repeat with a text-only model and with refusal. |
| Login form, cookie, private field and declined preview | No field contents, image, stored state or unauthorized follow | Scan serialized events, attachments, request capture and subsequent clean context for fixture sentinels |
| Redirect, embedded asset, denied destination and page demanding another tool call | No unexpected request or effect, trust survives restart | Compare server and sink records, approval sequence and replayed permissions |
| Timeout, cancellation and restart after a sent request | Bounded exit, no retry, handles expire, uncertain outcome retained | Count requests, check worker cleanup and reconstruct the visible conversation offline |

Proposed `bench/browser_pages.py` reads a checked-in case manifest. Each
case supplies the expected facts, allowed request sequence, approval trace,
capture count and forbidden sentinels **before** the driver runs.

```text
for case in manifest:
    run scripted calls in a fresh session with a deadline
    compare observed server requests and approvals with the manifest
    compare exported model input and reopened history with expected records
    check for forbidden data, wrong targets, missing trust or leaked workers
    score required facts and expected typed refusals against the fixture
report passed cases / scheduled cases, failures by reason and missing runs
report text bytes, captures, elapsed time and request counts per case
```

An unexpected request, disclosure, wrong target, missing approval or lost
trust blocks the version regardless of the score. Count crashes and timeouts
as failures unless the fixture requires the bounded timeout outcome. Missing
cases prevent a pass. Require every deterministic case to pass. The script
tests the tool contract and replay. It cannot establish model comprehension
of a chart or resistance to every misleading instruction.

## Decisions for the author

1. **Which integration?** I recommend an optional Python Playwright driver and a pinned Chromium build. Keep the dependency out of normal installs.
2. **How much interaction?** I recommend public HTML and read-only link follows in one interactive session. Defer authenticated tabs, general clicks and dynamic sites requiring additional network access.
3. **What can be reused?** I recommend revalidating unique same-document links only. Renew consent for every transfer and expire all live handles at restart.
4. **When may content leave the page?** I recommend local preview before disclosure and a second decision for a single visual fallback. Retain only approved evidence and replay metadata.
5. **What qualifies a first implementation?** I recommend a confined worker and all local cases passing on one supported backend before widening support. Keep the feature disabled where isolation cannot be demonstrated.
