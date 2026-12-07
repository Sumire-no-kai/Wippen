"""Bound same-project history scans and propagate the source session's marker."""

import json
import os
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
import stat
from time import monotonic

from ..core.rule_items import project_identity
from ..core.sessions import HistoryTrust, ResumeError
from .recall import Hits, matching_excerpt, record_text

PAST_BYTES = 8 * 1024**2
PAST_SECONDS = 1.0


class ScanStopped(Exception):
    """The scan cannot prove complete results for another session within budget."""


@dataclass
class ScanBudget:
    deadline: float
    bytes_left: int

    def check(self):
        if monotonic() >= self.deadline or self.bytes_left <= 0:
            raise ScanStopped

    def read_record(self, stream) -> dict | None:
        self.check()
        line = stream.readline(self.bytes_left)
        self.bytes_left -= len(line)
        if not line:
            return None
        if not line.endswith(b"\n"):
            if self.bytes_left == 0:
                raise ScanStopped
            raise ValueError("Incomplete session record.")
        record = json.loads(line)
        # Valid JSON of another shape would fail later with an error outside
        # the per-log handling, ending the whole search for one damaged log.
        if not isinstance(record, dict) or not isinstance(record.get("data"), dict):
            raise ValueError("Expected a session record object.")
        return record


def _project(started: dict) -> str | None:
    if isinstance(identity := started.get("project_identity"), str):
        return identity
    if isinstance(directory := started.get("workdir"), str):
        path = Path(directory)
        if path.is_absolute() and path.is_dir():
            return str(project_identity(path))
    return None


def _candidates(path: Path, budget: ScanBudget) -> list[Path]:
    entries = []
    with os.scandir(path.parent) as directory:
        for entry in directory:
            budget.check()
            if entry.name != path.name and entry.name.endswith(".jsonl") and entry.is_file(follow_symlinks=False):
                entries.append((entry.stat(follow_symlinks=False).st_mtime_ns, entry.name))
    return [path.parent / name for _, name in sorted(entries, reverse=True)]


def _open_history(path: Path):
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("Expected a regular session file.")
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


def _scan_one(stream, first: dict, query: str, budget: ScanBudget) -> tuple[Hits, bool]:
    hits = Hits()
    trust = HistoryTrust()
    identifier = first["session_id"]
    record = first
    while record is not None:
        trust.advance(record["event"], record["data"])
        if excerpt := matching_excerpt(record_text(record, tool_output=False), query):
            hits.add(f"Session {identifier}, sequence {record['sequence']}", excerpt[1])
        record = budget.read_record(stream)
    return hits, trust.untrusted


def search_past(path: Path, query: str, report_untrusted) -> str:
    """Return only sessions checked through EOF, so a late marker cannot be missed."""
    budget = ScanBudget(monotonic() + PAST_SECONDS, PAST_BYTES)
    hits = Hits()
    checked = searched = unreadable = 0
    stopped = False
    try:
        with _open_history(path) as current:
            first = budget.read_record(current)
        if first is None or first.get("event") != "session.started" or (project := _project(first["data"])) is None:
            return hits.result("Project history is unavailable for this session.")
        started = datetime.fromisoformat(first["time"])
        for candidate in _candidates(path, budget):
            checked += 1
            try:
                with _open_history(candidate) as stream:
                    row = budget.read_record(stream)
                    if row is None or row.get("event") != "session.started":
                        continue
                    data = row["data"]
                    if (data.get("parent_session_id") or _project(data) != project
                            or datetime.fromisoformat(row["time"]) >= started):
                        continue
                    results, marked = _scan_one(stream, row, query, budget)
                    searched += 1
            except (OSError, ValueError, TypeError, KeyError, RuntimeError, ResumeError):
                unreadable += 1
                continue
            before = hits.size
            for line in results.lines:
                hits.add_line(line)
            hits.omitted += results.omitted
            if marked and hits.size > before and report_untrusted is not None:
                report_untrusted("recall")
    except ScanStopped:
        stopped = True
    except (OSError, ValueError, TypeError, KeyError, RuntimeError):
        return hits.result("Project history could not be read.")
    progress = f"Searched {searched} prior project sessions, checked {checked} logs, read {PAST_BYTES - budget.bytes_left:,} bytes."
    if unreadable:
        progress += f" {unreadable} logs could not be read."
    if stopped:
        progress += " The scan budget was reached."
    return hits.result(progress)
