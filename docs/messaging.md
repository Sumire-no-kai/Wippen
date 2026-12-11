# Session messaging

[Tracking issue #371](https://github.com/Sumire-no-kai/Wippen/issues/371) implements the
[design reviewed in #368](https://github.com/Sumire-no-kai/Wippen/blob/8a579369cdcb911d3c1163b69b5bab9c840fe89e/docs/stage-4-messaging.md).
This engineering record follows the implementation. Use it alongside the
[architecture](architecture.md) and [on-disk format](session-format.md#log-versions-and-resume).

## Why two files?

The recipient owns the only writer of its conversation. While it is streaming
or waiting on tools, the terminal and other agents need to accept work without
editing that history. An in-memory queue loses accepted input on process exit.
Giving each producer a journal writer would allow a new input between a tool
call and its paired result. A per-session private spool keeps acceptance and
delivery distinct without adding a database.

1. The host chooses an identity and sender. Under one lock, allocate a
   recipient sequence, publish the item and only then acknowledge it.
2. At an eligible boundary, take the oldest eligible prefix. The recipient
   finishes its tool batch first. Queued inputs wait for a separate run.
3. Commit the exact text and receipts together. Sync this record before
   making the next request. Any inherited trust restriction is recorded first.
4. On reads, subtract journaled IDs. The next enqueue or discard physically
   prunes them. This avoids another write on the request path. Stale bytes
   can remain until that rewrite or session deletion.

The implementation uses `<id>.inbox/pending.jsonl` alongside the log so deletion
can reuse the artifact lifecycle. A header holds the next sequence. An
in-process mutex serializes senders to the same live session. The stable
sidecar lock survives replacement of the data file. Close the staged file
before replacing it on Windows. A bounded rewrite costs O(pending bytes)
per enqueue but a torn temporary file leaves the previous generation readable.
Never guess how to repair a corrupt published snapshot. Reject the operation
and name the inbox. The normal limit is 64 pending messages of up to 8 KiB
each. Completions use separate capacity. The receipt index grows with
delivered messages and rebuilds during ordinary replay.

## What can a receipt prove?

| Interruption | Recovery |
|---|---|
| Before atomic publication | No acknowledgement. The composer retains the draft. |
| Publication succeeded, receipt missing | The item remains pending. Reusing the same ID returns its original sequence. |
| Journal receipt synced, old spool still present | Replay the recorded text once. Ignore that ID in the spool, including after rewind. |
| Provider failed after delivery | Preserve the delivered context. The receipt proves local admission only. It says nothing about provider processing or an external side effect. |
| Branch at an earlier input | Copy retained journal history. Do not copy pending mail or an active worker. |

[Inbox tests](../tests/test_inbox.py) exercise concurrency, capacity, publication
failure, corrupt input, interruption, trust, ordering and the wake counter.
Check [the loop](../wippen/core/loop.py) against
[replay](../wippen/core/sessions.py) when changing the commit boundary.
Compare the next model window before and after replay, including tool result order.
