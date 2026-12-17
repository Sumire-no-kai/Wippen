# Locating one diagnostic inside a large result

Measured on 2026-12-17 with Python 3.13.5 on macOS arm64, base 694c867.
Run `python -m bench.output_previews` from the repository root. The fixture
has 241 rows with a nested error at index 120. A multibyte separator before
the error makes byte offsets differ from character offsets. The malformed
case removes the final closing brace. All inputs are synthetic, safe text.

The baseline uses Wippen's MCP text path and saved-output capture. It keeps
the beginning of the result and an omission note. The alternative scans the
same text for JSON structure, prioritizes short error summaries and labels
omitted arrays, values and cut summaries within a 2,048-byte presentation
budget. Invalid JSON falls back to a UTF-8-safe text prefix. Both paths use
the current archive. Search uses the literal error key with the existing
archive matcher. Read-back uses the session-scoped byte-range tool. Only a
complete verified line gets an offset in the alternative.

| Fixture | Source bytes | Current bytes | Alternative bytes | Saved bytes | Complete diagnostic offset |
| --- | ---: | ---: | ---: | ---: | ---: |
| Complete | 28,834 | 10,251 | 524 | 28,834 | 14,348 |
| Cap before diagnostic | 28,834 | 10,282 | 540 | 14,348 | unavailable |
| Cap inside diagnostic | 28,834 | 10,282 | 540 | 14,423 | unavailable |
| Cap after diagnostic | 28,834 | 10,282 | 574 | 14,499 | 14,348 |
| No storage available | 28,834 | 10,208 | 468 | 0 | unavailable |
| Invalid JSON | 28,833 | 10,251 | 687 | 28,833 | 14,348 |

The current preview omitted the diagnostic in every case. A caller who
already knows the search term can retrieve it from the same three archives
with either preview. All three read-backs matched the full original line,
SHA-256 `184b05e304ddf40b3d39ea0414e554f5b0e351e1df57a5a7af4eec36753e78de`.
A hit inside a truncated line was insufficient. In valid JSON the alternative
can summarize the live error even without storage. The summary is explicitly
incomplete and carries no retrieval claim for missing bytes.

The sizes are not a like-for-like saving. The current preview spends its bytes
on the first 84 ordinary rows, which a model can use directly. The alternative
shows none of them, so a caller that needs the rows must read the archive.

Keep the current default. This experiment measures presentation size on a
known fixture. It parses the entire text in memory, assumes a single diagnostic
on its own line and does not test arbitrary inputs, actual model retrieval,
secret detection or latency. The same data as compact JSON is one long line,
where the prototype's line check cannot confirm a read-back. A production
version would need bounded parsing, redaction before inspection and safe
fallback for compact or deeply nested JSON.
