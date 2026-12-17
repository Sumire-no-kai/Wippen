# Offline tool catalog comparison

Measured 2026-12-17, macOS arm64, Python 3.13.5, Wippen base 694c867.
Run `python -m bench.tool_catalogs` from the checkout with test dependencies.
Two consecutive runs produced identical numbers. Each catalog has four
servers with 16 tools each. Width counts optional string filters in addition
to the required query. Each server uses the same short names.

The table measures actual HTTP generation body bytes at mock transports.
The eager fixture exposes all schemas. Summary uses the current loader.
Grouped advertises server counts, a six-entry page browser and the loader.
The script knows the last page and asks for it directly. That is optimistic.
A literal cross-language miss falls back to browsing all pages, without
translation. Every qualified name is reachable. An ambiguous short name
alone cannot load a tool.

Columns identify the request producing each call and the request carrying
its result. For full, the first request invokes the target. For summary,
the first request asks to load it. For grouped, the first request asks for
the page. The invoke request contains the newly loaded schema in lazy modes.
Gemini always uses full definitions because its adapter has no inline
declaration route. A dash indicates no load request. Totals count each
request once, excluding the identical replay probe.

| Protocol | Width | Strategy | First | Load | Invoke | Result | Total |
| --- | ---: | --- | ---: | ---: | ---: | ---: | ---: |
| anthropic | 0 | full | 11425 | — | 11425 | 11696 | 23121 |
| anthropic | 0 | summary | 4678 | 4678 | 5370 | 5641 | 15689 |
| anthropic | 0 | grouped | 911 | 1465 | 2157 | 2428 | 6961 |
| anthropic | 24 | full | 139809 | — | 139809 | 140080 | 279889 |
| anthropic | 24 | summary | 4678 | 4678 | 7376 | 7647 | 19701 |
| anthropic | 24 | grouped | 911 | 1465 | 4163 | 4434 | 10973 |
| chat-completions | 0 | full | 13328 | — | 13328 | 13590 | 26918 |
| chat-completions | 0 | summary | 4754 | 4754 | 5392 | 5654 | 15800 |
| chat-completions | 0 | grouped | 1016 | 1565 | 2203 | 2465 | 7249 |
| chat-completions | 24 | full | 141712 | — | 141712 | 141974 | 283686 |
| chat-completions | 24 | summary | 4754 | 4754 | 7398 | 7660 | 19812 |
| chat-completions | 24 | grouped | 1016 | 1565 | 4209 | 4471 | 11261 |
| openai | 0 | full | 13539 | — | 13539 | 13812 | 27351 |
| openai | 0 | summary | 4855 | 4855 | 5523 | 5796 | 16174 |
| openai | 0 | grouped | 1119 | 1664 | 2332 | 2605 | 7720 |
| openai | 24 | full | 141923 | — | 141923 | 142196 | 284119 |
| openai | 24 | summary | 4855 | 4855 | 7529 | 7802 | 20186 |
| openai | 24 | grouped | 1119 | 1664 | 4338 | 4611 | 11732 |
| gemini | 0 | full | 12523 | — | 12523 | 12772 | 25295 |
| gemini | 0 | summary | 12523 | — | 12523 | 12772 | 25295 |
| gemini | 0 | grouped | 12523 | — | 12523 | 12772 | 25295 |
| gemini | 24 | full | 140907 | — | 140907 | 141156 | 282063 |
| gemini | 24 | summary | 140907 | — | 140907 | 141156 | 282063 |
| gemini | 24 | grouped | 140907 | — | 140907 | 141156 | 282063 |

Each continuation passed [the prefix comparison](request_prefix.md) and the
post-use request was byte-identical after log replay with a fresh adapter.
Premature calls were refused and loading twice added no second declaration.
The catalog is a fixed snapshot. This fixture performs no external action.

Grouped disclosure cuts initial bytes here, at the cost of an additional
round trip even with the correct page known. Keep current defaults. Bytes
cannot establish tool choice, latency, token billing or reliability. With
owner approval, compare randomized matched runs across schema sizes, server
counts, similar names and languages, withholding target and page hints.
Measure first-choice accuracy, eventual completion, wrong calls, extra
requests, elapsed time and actual usage. Keep permissions and model fixed.
