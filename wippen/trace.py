"""Export a session and its linked children as one offline OTLP JSON request."""

import argparse
import json
import os
import stat
import sys
from collections import deque
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

from .core.session_visibility import SESSION_ID, is_hidden
from .core.sessions import ResumeError, _complete_lines, _records
from .tools.recall_past import _open_history


_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_INTERNAL, _CLIENT = 1, 3
_FAILURES = ("error", "interrupted", "cancelled", "compaction_error", "context_limit", "abandoned")


def _time(row: dict) -> int:
    timestamp = row["time"]
    if timestamp.tzinfo is None:
        raise ValueError("A trace needs timestamps with time zones.")
    value = ((timestamp - _EPOCH) // timedelta(microseconds=1)) * 1_000
    if not 0 < value < 2**64:
        raise ValueError("Timestamp outside the OTLP range.")
    return value


def _attribute(key: str, value: str) -> dict:
    return {"key": key, "value": {"stringValue": value}}


def _number(span: dict, key: str, value: object) -> None:
    # Log values are user or model controlled. Export only bounded integers
    # and labels selected here, never arbitrary strings from the event.
    if type(value) is int and 0 <= value < 2**63:
        span["attributes"].append({"key": f"wippen.{key}", "value": {"intValue": str(value)}})


def _finish(span: dict, end: int, failure: str | None = None) -> None:
    span["endTimeUnixNano"] = str(max(int(span["startTimeUnixNano"]), end))
    if failure:
        span["status"] = {"code": 2}
        span["attributes"].append(_attribute("error.type", failure))


@dataclass(frozen=True)
class _Child:
    identifier: str
    parent: str | None  # None when the link was copied into a branch
    turn: int
    call: str
    span: dict
    time: int
    record: int


class _Trace:
    def __init__(self):
        self.identifier = uuid4().hex
        self.spans = []
        self.children = deque()
        self.seen = set()

    def span(self, name: str, parent: dict | None, start: int, record: int, kind: int = _INTERNAL) -> dict:
        span = {
            "traceId": self.identifier, "spanId": uuid4().hex[:16],
            "name": f"wippen.{name}", "kind": kind,
            "startTimeUnixNano": str(start), "attributes": [],
        }
        if parent is not None:
            span["parentSpanId"] = parent["spanId"]
        _number(span, "record", record)
        self.spans.append(span)
        return span

    def read(self, path: Path, child: _Child | None = None) -> None:
        if not stat.S_ISREG(path.lstat().st_mode):
            raise ValueError("Expected a regular log.")
        with _open_history(path) as stream:
            if not os.path.samestat(path.lstat(), os.fstat(stream.fileno())):
                raise ValueError("Log changed while opening.")
            rows = _records(_complete_lines(stream))
            first = next(rows, None)
            if first is None or first["event"] != "session.started":
                raise ValueError("Missing session start.")
            source = first["session_id"]
            if child is not None:
                data = first["data"]
                if (source != child.identifier or child.parent not in (None, data.get("parent_session_id"))
                        or data.get("parent_turn") != child.turn or data.get("parent_call_id") != child.call):
                    raise ValueError("Mismatched child session.")
            self.seen.add(source)
            self.session(source, first, rows, child.span if child else None)

    def session(self, source: str, first: dict, rows, parent: dict | None) -> None:
        end = _time(first)
        root = self.span("session", parent, end, 1)
        # A branch copies the links of the session it came from, whose children
        # name that session, or an earlier one, as their parent.
        owner = None if first["data"].get("forked_from_session_id") else source
        turn = model = last_attempt = None
        pending = {}
        tools = {}
        session_status = "incomplete"

        def close_open(when: int, *, complete_turn: bool = False):
            nonlocal turn, model, last_attempt
            for span in pending.values():
                _finish(span, when, "incomplete")
            pending.clear()
            if model is not None:
                # Keep failed attempts visible even if the final attempt succeeds.
                failure = "model_error" if "status" in last_attempt else None
                _finish(model, int(last_attempt["endTimeUnixNano"]), failure)
                model = last_attempt = None
            if turn is not None:
                _finish(turn, when, None if complete_turn else "incomplete")
                turn = None

        for row in rows:
            event, data, record = row["event"], row["data"], row["sequence"]
            previous, end = end, _time(row)
            if event in ("session.resumed", "turn.started"):
                close_open(previous)
                session_status = "incomplete"
                if event == "turn.started":
                    turn = self.span("turn", root, end, record)
                    _number(turn, "turn", data.get("turn"))
                continue
            if event in ("session.finished", "turn.finished"):
                close_open(end, complete_turn=event == "turn.finished")
                if event == "session.finished":
                    session_status = "session_error" if data.get("stop_reason") in _FAILURES else None
                continue

            container = turn or root
            number = data.get("turn")
            call = data.get("call_id")
            if event in ("subagent.background_started", "subagent.linked"):
                identifier = data.get("child_session_id")
                if (isinstance(identifier, str) and SESSION_ID.fullmatch(identifier)
                        and type(number) is int and isinstance(call, str)):
                    origin = tools.get((number, call), container)
                    self.children.append(_Child(identifier, owner, number, call, origin, end, record))
                else:
                    raise ValueError("Invalid child reference.")
                continue

            attempt = data.get("attempt", 1)
            if event in ("model.started", "model.finished"):
                name, key, start = "model.attempt", ("model", attempt), event == "model.started"
                if model is None:
                    model = self.span("model", container, end, record)
                container = model
            elif event in ("context.compaction_started", "context.compacted"):
                name, key, start = "compaction", ("compaction", attempt), event == "context.compaction_started"
            elif event in ("tool.started", "tool.finished"):
                if not isinstance(call, str):
                    raise ValueError("Invalid tool reference.")
                name, key, start = "tool", ("tool", call), event == "tool.started"
            else:
                continue

            if start or key not in pending:
                # A skipped tool or a legacy attempt may only have an end.
                if key in pending:
                    raise ValueError("Duplicate operation start.")
                span = self.span(name, container, end, record, _INTERNAL if name == "tool" else _CLIENT)
                if name == "tool":
                    tools[number, call] = span
                else:
                    _number(span, "attempt", attempt)
                    if name == "model.attempt":
                        last_attempt = span
                pending[key] = span
                if start:
                    continue
                span["attributes"].append(_attribute("wippen.start", "missing"))
            span = pending.pop(key)
            _number(span, "tokens", data.get("tokens"))
            _number(span, "elapsed_ns", data.get("elapsed_ns"))
            failed = (data.get("normalized_stop_reason") in _FAILURES or data.get("status") in _FAILURES
                      or data.get("is_error") is True or data.get("outcome") == "unknown")
            _finish(span, end, "operation_error" if failed else None)
        close_open(end)
        _finish(root, end, session_status)


def export_trace(path: Path) -> dict:
    """Build a single ExportTraceServiceRequest without reading any sidecars."""
    trace = _Trace()
    trace.read(path)
    while trace.children:
        child = trace.children.popleft()
        if child.identifier in trace.seen:
            continue
        target = path.with_name(f"{child.identifier}.jsonl")
        if is_hidden(target) or not target.exists():
            trace.seen.add(child.identifier)
            missing = trace.span("session", child.span, child.time, child.record)
            _finish(missing, child.time, "unavailable")
        else:
            trace.read(target, child)
    return {"resourceSpans": [{
        "resource": {"attributes": [_attribute("service.name", "wippen")]},
        "scopeSpans": [{"scope": {"name": "wippen.trace"}, "spans": trace.spans}],
    }]}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("log", type=Path, help="Path to the session JSONL file")
    args = parser.parse_args(argv)
    try:
        request = export_trace(args.log)
    except (OSError, ResumeError, TypeError, ValueError, RecursionError):
        print("Could not export the session. Check the log and its child references.", file=sys.stderr)
        return 1
    print(json.dumps(request, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    sys.exit(main())
