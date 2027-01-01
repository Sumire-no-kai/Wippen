# Draft for stage 6: read a public page without a browser

A developer asks whether an option is still required. Fetch the approved
API guide once, show its headings if it is long, then read the relevant
section locally.

The [2027-01-01 decision](https://github.com/Sumire-no-kai/Wippen/pull/542)
in the [plan](plan.md#decision-record) sets the scope for macOS, Linux and
native Windows together. In the recorded Mac comparison, one plain request
covered at least 86% of the rendered text on 26 of 30 developer pages.
Coverage measured the overlap of five-word sequences.
The median page had about 39,000 characters. Finding a section matters
even when the whole page is available.

This is a design for review. I recommend an opt-in tool in the interactive
primary session. Leave the catalog and model requests unchanged when it
is off. The examples, error messages and tests below are proposals.

## One question before each visit

The author or the model can propose a full URL. A model might call
`read_page(url="https://docs.example/guide?version=2")`. Before any
DNS lookup, Wippen checks the address locally. The user sees one question.

> GET `https://docs.example/guide?version=2` to check the option?
> The site will see this request. The model and session log will receive
> the approved address and filtered page text.

Show the entire address including the query, in a wrapping, control-safe
display. Never shorten it to the host. Refuse if it cannot be shown in
full. Approval covers that one GET and its filtered result. No second
question follows the response. A refusal or missing human answer ends the
visit before DNS. No inherited shell grant, `--yes` or unattended approval.

A redirect to `/guide/v2?lang=en` is a new address, even at the same host.
Close the first response, resolve the location against the request URL
locally, repeat all checks and ask about the new full address. Refusing it
leaves exactly one GET. Follow only explicit HTTP redirects with one valid
location, stop on a loop or after three redirects, and ignore automatic
refreshes in HTML. A link or a fresh visit also needs its own question.
There is no automatic retry. A GET can change remote state.

[WebFetch](https://code.claude.com/docs/en/tools-reference#webfetch-tool-behavior)
and [OpenCode's fetch](https://github.com/anomalyco/opencode/blob/46edf436f74c484b6d953b64de7c7ca81f1ff0c9/packages/core/src/codemode/fetch.ts)
allow site-level decisions (checked 2027-01-01). Remembering approval for a
site in Wippen is an option for later.

### What counts as a known secret

Check proposals, redirect locations and extracted links **before** displaying
them. Reject URL credentials outright. Check the original spelling, the
resolved URL the client would send and decoded components, including query
names and values. Inspect the fragment before dropping it from the request.
Decode for inspection only. Preserve query order, repeated keys and escaping
on the wire. Reject malformed escapes, controls or ambiguous parsing.
Refuse a match without quoting it or offering a redacted request.

- [`redact_text`](../wippen/core/saved_outputs.py) recognizes exact nonempty
  values supplied by its caller. The [CLI](../wippen/cli.py) passes the
  active provider key to memory. Supply that same value here. The
  [MCP proxy filter](../wippen/tools/mcp_tools.py) knows its own temporary
  password and encoded login locally. There is no global list of secrets.
- [`redact_memory`](../wippen/core/memory_privacy.py) also recognizes common
  provider and repository token prefixes, some cloud access key IDs, JWT
  shapes, private key blocks, URL passwords, bearer and Basic authorization
  forms and assignments such as `api_key=`, `password=` and `access_token=`.
  Reuse the match rules for refusal. A sample token in documentation can
  match too.
- An unfamiliar signed link, an opaque identifier under an ordinary
  parameter name, a transformed credential or a personal detail can pass.
  Do not search the user's environment for more candidate values. Showing
  the query lets the user spot disclosures the filter missed.

## One bounded request

Use the existing `httpx2` client with `httpcore2`. Bind approval to the
exact prepared HTTPS GET, including authority, path and query. Compare
again at dispatch. A host grant alone cannot enforce the path inside TLS.
Use a fresh client per address with environment settings and redirects off,
no authorization, client certificate, cookies, referrer or caller-supplied
headers. Ignore cookie updates. No browser, subrequests, scripts or forms.

| Existing code | Reuse | Change for a page |
| --- | --- | --- |
| [`outbound_policy.py`](../wippen/safety/outbound_policy.py) | `Destination` normalizes host and port. Use `decide_destination` first without a grant or DNS answers. Only an eligible public target can go to the user. | Reject local names and non-public literals. After consent issue an expiring `EndpointGrant` for the exact host and port with no private addresses or loopback exception. |
| [`outbound_broker.py`](../wippen/safety/outbound_broker.py) and [`remote_endpoint.py`](../wippen/safety/remote_endpoint.py) | `connection_route` checks the grant before resolution and filters numeric answers afterwards. `_RouteBackend` dials only those addresses. Retain the original hostname for TLS verification and the request authority. | Reuse `RemoteOrigin.from_url` for the origin part only. MCP accepts HTTP too, approves an origin, and `RemoteOrigin.grant` can admit a private literal or loopback. Do not use that grant here. No approved address left means stop, never fall back to direct DNS. |
| `ApprovedRemoteTransport` and `_ResponseStream` | Reuse the private connection lifetime, TLS settings, identity check, streaming byte counter and cleanup. | MCP keeps a pool for a server, clears the GET read timeout, allows unbounded successful event streams and otherwise caps bodies at 32 MiB. A page has none of those exceptions. |

Use one **10 s** elapsed budget across the visit, including DNS, connect,
TLS, redirects and reading the last byte. Pause it only while waiting for
the user. A slow stream or a new hop cannot reset it. Close the response
and route on every exit. If interrupted after sending, record that the
remote outcome may be unknown.

Accept a successful HTML document only. Reject downloads, challenges,
sign-in forms and non-HTML responses. Limit the HTML to **5 MiB after
content decoding**, before character conversion. Check the stream even
without a reliable length. At the first excess byte stop and discard the
body.

### Do sites honor identity encoding?

Request [`Accept-Encoding: identity`](https://www.rfc-editor.org/rfc/rfc9110.html#section-12.5.3).
On 2027-01-01 I sent a fresh GET to each of the 30 developer pages in
the earlier sample. All 26 HTTP 200 responses, both redirects and both
refusals omitted `Content-Encoding`. I checked only the first response.

I recommend accepting only an absent encoding or a single `identity`.
Reject any other coding before the client decompresses a chunk, report
that the site returned unsupported compression and stop. This keeps the
streaming count equal to the decoded size. It costs access to some sites
but avoids an unbounded expansion or an unapproved second request.

<details>
<summary>Reproduce the encoding check</summary>

On macOS, use curl 8.14.1 with `-q`, one HTTPS GET per URL, no redirects
or cookies, a 10 s timeout and a 5 MiB transfer cap. Send `Accept: text/html`,
`Accept-Encoding: identity` and `User-Agent: Mozilla/5.0 (compatible; doc-reader-test)`.
Record the status and `Content-Encoding`, discarding the body. Django and
GitHub Docs redirected. npm and Stack Overflow returned 403.

[Python](https://docs.python.org/3/library/asyncio-task.html),
[MDN](https://developer.mozilla.org/en-US/docs/Web/API/Fetch_API/Using_Fetch),
[Node.js](https://nodejs.org/api/fs.html),
[React](https://react.dev/reference/react/useEffect),
[Next.js](https://nextjs.org/docs/app/getting-started/fetching-data),
[Django](https://docs.djangoproject.com/en/stable/topics/db/queries/),
[FastAPI](https://fastapi.tiangolo.com/tutorial/body/),
[pytest](https://docs.pytest.org/en/stable/how-to/fixtures.html),
[Playwright](https://playwright.dev/python/docs/locators),
[SQLite](https://sqlite.org/fts5.html),
[Tokio](https://docs.rs/tokio/latest/tokio/),
[Go](https://pkg.go.dev/net/http),
[Rust](https://doc.rust-lang.org/std/vec/struct.Vec.html),
[Kubernetes](https://kubernetes.io/docs/concepts/workloads/pods/),
[Docker](https://docs.docker.com/reference/dockerfile/),
[Microsoft](https://learn.microsoft.com/en-us/dotnet/csharp/language-reference/keywords/async),
[AWS](https://docs.aws.amazon.com/AmazonS3/latest/userguide/Welcome.html),
[GitHub Docs](https://docs.github.com/en/actions/writing-workflows/workflow-syntax-for-github-actions),
[Claude Code](https://code.claude.com/docs/en/tools-reference),
[OpenAI](https://developers.openai.com/api/docs/guides/function-calling),
[PostgreSQL](https://www.postgresql.org/docs/current/sql-select.html),
[Apple](https://developer.apple.com/documentation/swiftui/view),
[Tailwind](https://tailwindcss.com/docs/flex),
[Vue](https://vuejs.org/guide/essentials/reactivity-fundamentals.html),
[Stripe](https://docs.stripe.com/api/charges),
[Redis](https://redis.io/docs/latest/commands/set/),
[PyPI](https://pypi.org/project/httpx/),
[npm](https://www.npmjs.com/package/zod),
[CPython](https://github.com/python/cpython/issues/100000),
[Stack Overflow](https://stackoverflow.com/questions/231767/what-does-the-yield-keyword-do-in-python).

</details>

## From HTML to a useful answer

Parse the response locally. Keep headings, paragraphs, code, lists,
table headers and rows in order. Drop scripts, styles, hidden markup,
controls and form values. Resolve relative hyperlinks against the document
URL, honoring any valid HTML base, without making a request. Return the label and
**full absolute address**, including any query, for an eligible link.
Remove secret-bearing and disallowed targets, scrub labels and quoted URLs
in prose too, and fail closed if filtering fails. Never print a shortened
URL that could be mistaken for a usable link. Recheck any proposed visit.

### Long pages

For the reader, budget **10,000 UTF-8 bytes** per result using
[`TEXT_LIMIT`](../wippen/tools/workspace.py), including the heading
list, links and continuation instructions. Return a short guide in full.
For a longer guide, start with an outline like this one.

```text
https://docs.example/guide?version=2
1  Overview
2  Options
3    Timeout
4  Examples
For the timeout rule, request section 3 from this visit (call 17).
```

I recommend a `section` argument on `read_page`. With that argument the
operation is strictly local. Here is a follow-up and its result.

```text
read_page(url="https://docs.example/guide?version=2", section=3, from_call="17")
The timeout is optional. See Defaults (https://docs.example/defaults?version=2).
```

Opening Defaults starts a new visit.

- Number headings in reading order, preserving their level. A section
  extends to the next heading of any level. Number introductory material
  too. Give a page without headings numbered blocks at paragraph boundaries,
  with a few opening words for each. Repeated titles remain distinct.
- Use `section="outline"` for more headings. For either an outline or a
  long section return the next byte offset within it. Prefer a paragraph
  or line break, otherwise cut at a complete UTF-8 character. Reserve
  space for continuation and ensure progress. Omit a link that cannot
  fit intact and say so.
- Keep one immutable, filtered copy in the session. Check the URL and
  source call ID against the visit that produced the outline before
  applying a section number or offset. A new visit to any URL
  invalidates the previous selection. After eviction or resume, report
  that the section expired. Never fetch on a cache miss.

[`read_saved_output`](../wippen/tools/saved_output.py) already checks session
membership and reads byte ranges with UTF-8 boundary handling. It would
need a heading-to-byte map. The [store](../wippen/core/saved_outputs.py)
can save only a prefix (2 MiB per output, 64 MiB per session), so an
outline could advertise a section never saved. Keeping the filtered
copy in memory avoids a second persistent copy and lets the caller ask
for a heading directly. Bound the copy as well, for example to 5 MiB
of filtered UTF-8 including expanded links. Report an overflow explicitly
instead of advertising missing sections.

### When a page may need scripts

First distinguish HTTP failures, sign-in pages and access challenges.
A successful status alone is insufficient. On 2027-01-01 the
[PyPI project URL](https://pypi.org/project/httpx/) returned a client
challenge in a follow-up GET with the same headers. Report blocked access
even if the challenge asks for JavaScript. Do not attempt it.

If there is no meaningful article, code, table or link list, check for a
`noscript` requirement or an empty application root with script loaders.
Treat any notice as untrusted evidence.
[Apple's View page](https://developer.apple.com/documentation/swiftui/view)
showed both signals. I suggest this message.

> This page may require JavaScript. I found no readable article in the
> downloaded HTML. Wippen did not run scripts.

Treating short pages as script shells would misclassify the readable
[Example Domain](https://example.org/) and [CERN index](https://info.cern.ch/)
(checked 2027-01-01). Even Example Domain included a script in this check.
Keep useful static content. If an article is present but a separate panel
explicitly requires scripts, identify the gap. With no evidence either way,
report that no readable text was found. Static HTML cannot prove completeness.

## What reaches the log and the model

Record each approved full address in order, including its query, the
outcome and the exact filtered text returned by each call. Include outline
pages, omissions and continuation information. Keep raw HTML, headers,
cookies and the unused remainder of a long page out of the log. A rejected
address adds only a reason to the reader's diagnostics. The
[existing transcript](session-format.md) can already contain the user's
message or a `model.finished` tool argument before dispatch. A check in
the reader cannot erase that earlier input. Test this distinction with
synthetic values.

Write `security.context_marked` on first exposure, before `tool.finished`
can return any remote content, including headings and links. Keep the context
marked through section reads, delegation, compaction and resume. Page text cannot
grant permission for a follow-up action. The [current event sources](../wippen/core/events.py)
are a closed set. Adding a web source needs a compatible reader and a
[log version change](session-format.md#log-versions-and-resume) at first
use. Replay the recorded results without restoring consent or making a GET.

With no second preview the user cannot catch an unexpected personal detail
in a public ticket before it reaches the model and log. Public destinations,
credential-free requests, login checks and filtering reduce exposure.
The trust marker constrains later actions. It cannot undo disclosure.

## Local acceptance cases

Run the same fixtures on macOS, Linux and native Windows. Use scripted
answers, a fake clock, synthetic HTML, a test resolver and a recording
transport. Exercise the production policy with controlled DNS answers.
An offline scorer in `bench/` would compare the ordered questions,
requests, trust transition and replayed text to a fixed manifest.

| Case | What must be observed |
| --- | --- |
| User URL, model URL, refusal | Show the complete query. One approval precedes DNS and one GET. Refusal makes neither a lookup nor a request. |
| Credentials in a proposal, redirect or link | Plain and percent-encoded matches produce no prompt or request for that target. No echo in the reader result, diagnostics or approval record. |
| Public, local, private and mixed DNS answers | Only checked public addresses are dialed. A changed answer is checked again. Certificate failure stops the visit. |
| Same-host redirect and relative link | Count one question per address. Declining the second leaves one GET. The full resolved link appears without a fetch. Loops stop. |
| Cookies, login form, challenge, download | No credentials sent, no cookie carried across hops, no protected content returned. |
| Missing length, compressed body, slow stream | Exactly 5 MiB fits. One byte over or unexpected encoding stops the read. Only human waiting is exempt from the 10 s budget. |
| Duplicate headings, no headings, long outline, long code line | Reassemble the expected text in order at multibyte boundaries. Every result fits. Local reads and expired selections make zero requests. |
| Empty script shell, short static page, mixed page | Distinguish a likely script requirement from short useful text and preserve the readable part. No scripts execute. |
| Misleading page instructions, cancellation, resume | Trust precedes content. No extra action, replayed permission or repeat request. Preserve an uncertain outcome after a sent request. |

Report passed cases out of scheduled cases per system, failures by reason
and missing cases separately. Require every case on all three systems.
An extra request, leaked fixture secret in reader output or lost marker
fails the check even if the answer is right.

## Second step: a browser for local development

A page under local development may need rendering and interaction. Keep
that separate from the public reader's network policy. [Playwright ARIA
snapshots](https://playwright.dev/python/docs/api/class-locator#locator-aria-snapshot)
offer structured output and the [Python driver](https://playwright.dev/python/docs/browsers)
requires matching browser binaries (checked 2027-01-01). On macOS, Chrome
159 with its own sandbox enabled crashed inside `sandbox-exec` with network
access denied in the 2027-01-01 experiment. Keep the browser sandbox on.
Screenshots, integration and confinement remain open. Verify the eventual
design separately on each supported system.
