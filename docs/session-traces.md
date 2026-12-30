# Export a session trace

Run this from the environment where Wippen is installed, or from the repository root.

```sh
python -m wippen.trace /path/to/session.jsonl > trace.json
```

Use a new destination. The shell truncates a redirected file before Python
opens the input. The command writes one OTLP JSON `ExportTraceServiceRequest`
to standard output. It does not start Wippen, contact a model, connect to a
collector or need an OpenTelemetry package. A malformed record or a child
whose parent metadata does not match causes a nonzero exit with no partial
request.

## What to look for

Compare `wippen.model` with its `wippen.model.attempt` spans. A successful
second attempt leaves the logical call successful. The gap between attempts
includes the retry wait. Tool spans can overlap. A background child can
outlive the tool that launched it.

| Span | Parent | Records |
| --- | --- | --- |
| `wippen.session` | Root or originating tool | One log, including resumes |
| `wippen.turn` | Session | `turn.started` through `turn.finished` |
| `wippen.model` | Turn or session | First through last attempt in that turn |
| `wippen.model.attempt` | Model | One generation request |
| `wippen.tool` | Turn | Start and result matched by call ID |
| `wippen.compaction` | Turn or session | One compaction attempt, including a manual request outside a turn |

`wippen.record` is the sequence number in the corresponding log.
`wippen.turn`, `wippen.attempt`, `wippen.elapsed_ns` and `wippen.tokens`
are optional integers. Missing token counts stay absent. Wall times come
from the log's UTC timestamps. A backward clock step cannot produce a
negative interval. A measured duration can differ from the interval
between records, for example when tool results are written in call order.

A final unterminated line is outside the log, as on resume. An unmatched
start ends at the last record before the next run or at the log's end
with `error.type=incomplete`. A legacy finish or skipped tool without a
start becomes a point with `wippen.start=missing`. The exporter follows
only linked session IDs in the same log directory. It includes a child
once across launch, settlement and follow-ups. A branch also includes the
children it inherited from the session it came from. Missing or archived child
logs appear as an `unavailable` session at the parent record.

## Privacy and format

The exporter creates new trace and span IDs. It omits prompts, replies,
commands, arguments, file paths, native usage objects, provider messages,
model names, tool names and raw identifiers. It never opens attachment or
tool-output archives. Timing, counts, failure categories and the shape
of the session can still reveal activity. Review the file before sharing.

The encoding follows [OTLP 1.12.0 JSON](https://opentelemetry.io/docs/specs/otlp/#json-protobuf-encoding).
IDs are hex, enums are integers, and 64-bit timestamps and counts are
decimal strings. The resource's [`service.name`](https://opentelemetry.io/docs/specs/semconv/resource/service/)
and [`error.type`](https://opentelemetry.io/docs/specs/semconv/general/recording-errors/)
follow OpenTelemetry Semantic Conventions 1.46.0. Span names and the
`wippen.*` attributes are specific to this exporter.

Checked on 2026-12-30 using the synthetic session in
[`tests/test_trace.py`](../tests/test_trace.py). The OpenTelemetry
Collector's [pdata v1.73.0 reader](https://pkg.go.dev/go.opentelemetry.io/collector/pdata@v1.73.0/ptrace/ptraceotlp#ExportRequest.UnmarshalJSON)
decoded all 12 spans, including the failed attempt, its successful retry,
two tools and a child. To repeat the reader check in a separate Go module,
pin that version of `ptraceotlp`, read the command's stdout into `data`
and call `request := ptraceotlp.NewExportRequest()` followed by
`request.UnmarshalJSON(data)`. Check the returned error and inspect
`request.Traces().ResourceSpans()`.
