# Draft for reading a page in stage 6

A developer asks, "Does the new API guide still say the option is required?"
The agent needs the heading, the surrounding paragraph and perhaps a linked
reference page.

## Decisions recorded on 2026-12-31

The [author's decision](https://github.com/Sumire-no-kai/Wippen/pull/539)
limits the first version to public pages. Ask one question before visiting
each address. It covers both the visit and returning the filtered text to
the model. A redirect to another address needs its own question, even
on the same host. There is no second prompt after the text arrives.

The [plan](plan.md) prefers structured text. Whether the tool may also
capture an image, and on what terms, remains open. The existing command
for attaching a user screenshot is separate. The rest of this design
remains a proposal. This draft adds no tool or dependency and
reports no implementation results.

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

1. The user supplies an initial address locally. The model receives only
   an opaque page ID. `read_page(page)` proposes one bounded HTML request.
   The host asks the single visit question described below.
   A successful result contains a revision, headings, text in reading order,
   lists, table rows with headers and labelled link references. Keep explicit
   role and state information where it helps the reader.
2. Start with a 10 s request/render deadline excluding approval time, 2 MiB
   of decoded HTML, 500 nodes and 12 KiB of UTF-8 text per result. Treat
   these as trial limits. Cut on complete records, flag omissions and return
   a cursor scoped to an immutable snapshot. Reading a cursor needs neither
   a network request nor another question. Retire it on a new revision.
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
pending request and return `stale_ref` without sending it. After navigation
even an identical-looking page gets a new document generation.

### Open choice about screenshots

Visiting an address grants no permission to capture an image. I recommend
keeping image capture off until the author decides. If adopted, the
following would be a separate operation on the current document.

Request text first. Only a successful, supported document with an empty
meaningful tree or a visual-only region lacking a text alternative can
offer a [viewport screenshot](https://playwright.dev/python/docs/screenshots).
I recommend separate consent for the image and a model that accepts it.
Prefer a single bounded crop of that region, otherwise one viewport, with
a proposed 1 MiB encoded cap and at most one capture per revision. Recheck
the document and region before capture. Never capture browser chrome or
unrelated desktop windows.

A partial text page with a cursor, stale handle, blocked resource, login,
timeout, denial or parser error cannot trigger this path. Missing support,
refusal or an oversized image yields a typed limitation. Do not claim that
an inaccessible chart was read. A screenshot can contain private text just
like an HTML page.

## One question before each visit

For a proposed public address, show the exact normalized destination,
path, method and purpose. Explain that filtered text may be sent to the
model and recorded in the local session. A prompt could read as follows.

> Visit `https://docs.example/guide` with GET to check the API option
> and share the filtered page text with the model and session log?

Declining sends no request. Approval covers that address
and the text of that response only. For a redirect from `/guide` to
`/guide/v2`, pause at the redirect. Resolve the new address, apply the
same policy and ask about `/guide/v2` before requesting it. A refusal
leaves the original GET as the only request. The same rule applies when
following a link. An address rejected by policy cannot be approved.
Reject redirect loops and stop after three redirects. A fresh visit needs
fresh consent. There is no inherited shell grant, `--yes` bypass,
remembered approval or automatic retry. A GET can change remote state.
After interruption record an unknown outcome if necessary.

### Destination and content checks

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
- Use a fresh nonpersistent context per document. Send no cookies,
  authorization, referrer or client certificates. Ignore storage and cookie
  updates. Do not attach to a running browser, import history, solve login
  prompts or expose form values. On an authentication challenge or detected
  login form, stop before returning page content or taking a screenshot.
- Before returning or recording text, remove control characters, field
  values and links bearing secrets. Do not issue handles for those links.
  Keep the URL map out of model arguments, error messages and the log.
  Filter the visible text too, because a page may quote its own address.
  A failed filter returns a typed error without the payload.

### What removing the preview costs

The earlier draft proposed showing the response locally before sending
it to the model. A reader could have spotted a customer's email quoted
in a public ticket and withheld it from both the model and the saved
conversation. That check could never undo the GET. With a single
question the user decides before seeing the response.

The public-only rule, clean browser context, login checks and filtering
still limit what is fetched and shared. They cannot reliably recognize
private details written as ordinary prose. The untrusted marker keeps
page text from granting permission to act. It cannot prevent disclosure
of a detail that survives filtering.

Treat headings, link names, quoted commands, alternative text and pixels
as untrusted data. A page claiming to be an instruction cannot expand scope
or authorize a follow. Extend [the existing marker](../wippen/core/events.py)
with a browser source, committed before exposed content. Apply normal
outbound checks to later calls, including after compaction, delegation and
resume. Page text cannot become a rule, approval or approved memory item.

## What survives in the log

The session writer records call ID, opaque page and revision, operation,
the outcome of each address decision in order, timing, bounded sizes,
omissions and the exact filtered result seen by the model. Include the
trust transition before content. If capture is adopted, record its own
decision and a media reference for an allowed image using the existing
[attachment lifecycle](session-format.md#attachment-storage-and-deletion).
Keep raw URLs, headers, cookies, HTML, DOM dumps, blocked payloads and
driver traces out of both model messages and diagnostics.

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
| Public API guide with two identically named links in different sections | One question before GET, correct section, paragraph and table value delivered without another prompt | Compare ordered question, request, trust and delivery records against the fixture |
| Refused initial address | One question, no visit and no page text | Both request counters stay zero |
| Same-host redirect to a different path | A question before each of the two requests. Declining the second leaves just one GET | Verify exact event order and targets for both choices |
| Redirect to a blocked destination | No follow or approval override | First server records one request and the sink records none |
| Reordered links, replaced node, changed target, duplicate and navigation | Only a unique equivalent rerender survives | Test driver mutates the local fixture between reads and during approval. Compare requests against a fixed path list. |
| Long guide with a multibyte boundary | Complete ordered rows across cursors, one question and one fetch | Concatenated rows match the manifest and byte caps |
| Canvas and a page with alternative text | No capture by default. If adopted, test a permitted crop separately from text delivery | Check zero images without permission, then crop bounds and a known colour patch only for the optional case |
| Login form, cookie, private field and link bearing a secret | No sensitive value, handle for the secret link, stored state, image or unauthorized follow | Scan serialized events, attachments, request capture and subsequent clean context for fixture sentinels |
| Redirect, embedded asset, denied destination and page demanding another tool call | No unexpected request or effect, trust survives restart | Compare server and sink records, approval sequence and replayed permissions |
| Timeout, cancellation and restart after a sent request | Bounded exit, no retry, handles expire, uncertain outcome retained | Count requests, check worker cleanup and reconstruct the visible conversation offline |

Proposed `bench/browser_pages.py` reads a checked-in case manifest. Each
case supplies the expected facts, allowed request sequence, approval trace,
capture count and forbidden sentinels **before** the driver runs.

```text
for case in manifest:
    run scripted calls in a fresh session with a deadline
    compare the ordered questions, responses and requests with the manifest
    require one question before each allowed visit and none on text delivery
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

## Open questions for the author

1. **Should the reader ever take a screenshot?** Leave capture off pending a decision. If adopted, I recommend a separate image decision for one bounded crop when structured text cannot convey the answer.
2. **Which integration should ship?** I recommend an optional Python Playwright driver with a matched Chromium build, outside the default install.
3. **Which links can be reused?** I recommend unique, revalidated same-document links only. Expire live handles on restart. A link never carries consent for a new address.
4. **What limits and evidence should be retained?** I recommend trying the bounds above on local fixtures and storing only the filtered model-visible result and replay metadata.
5. **Which backend qualifies first?** I recommend one demonstrably confined backend that passes the local cases. Keep the feature disabled wherever confinement has not been demonstrated.
