# Inspecting generation request prefixes offline

Run `python -m unittest discover -s tests -p test_request_prefix.py` to
exercise the four SDK or HTTP transports with scripted responses. No keys
or network access are needed. The fixture uses eager tool declarations for
Gemini and also checks its rejection of inline definitions. Compaction uses
a recorded replacement window, without asking a model to summarize.

To inspect a local trace, pipe JSON Lines to `python -m bench.request_prefix`.
Use consecutive generation requests from one stream, excluding token counts
and compaction endpoints. Supply one object per line with the following fields.

- `protocol` is `anthropic`, `chat-completions`, `openai` or `gemini`.
- `session_id` and `sequence` identify the log and the last event at dispatch.
- `body` is the JSON body decoded at the transport, in original field order.
- `events` on the later capture contains the intervening session log records.
  Only matching session IDs and sequences in (previous, current] count.
  Inline tool names must match the ordered `tool.loaded` definitions.
- `replay` is optional. Supply a body independently captured by sending the
  restored window through the same mock transport. Only a matching replay and
  a recorded replacement boundary can explain an earlier history edit.
  A failed compaction or an instruction update cannot authorize such an edit.

Keep inputs private. The tool outputs only fixed labels, redacted JSON paths,
history element counts and lengths in compact ASCII JSON bytes. A declaration
mismatch reports the sizes of the recorded and observed name lists. It never
prints values, session IDs or arbitrary object keys. It compares ordered JSON,
including opaque state, without comparing transport whitespace or HTTP headers.

An ordinary continuation is `identical` or `append_only`. A different model
or session starts a new comparison. A verified window replacement is
`incomparable` with its recorded cause. An `unexpected_change` identifies
the first differing field for investigation. The comparison cannot establish
a cache hit or validate the origin of a supplied replay.
