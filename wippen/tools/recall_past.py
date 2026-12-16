"""Bound past-session history scans and propagate the source session's marker."""

import json
import os
from dataclasses import dataclass
from pathlib import Path
import stat
from time import monotonic

from ..core.rule_items import project_identity
from ..core.session_visibility import is_hidden
from ..core.sessions import HistoryTrust, ResumeError
from .recall import Hits, matching_excerpt, record_text

PAST_BYTES = 8 * 1024**2
PAST_SECONDS = 1.0


class ScanStopped(Exception):
    """The scan cannot prove complete results for another session within budget."""


@dataclass
class ScanBudget:
    """The time limit covers the whole scan. Bytes count only this project's logs.

    Every log's first record must be read to learn its project. Charging those
    records would let other projects' and child sessions' logs in the shared
    state directory use up the budget before an older log of this project.
    """

    deadline: float
    bytes_left: int

    def check(self):
        if monotonic() >= self.deadline:
            raise ScanStopped

    def read_record(self, stream, *, charge: bool = True, probe_limit: int | None = None) -> dict | None:
        self.check()
        # An uncharged first record is still bounded by the whole byte budget.
        limit = self.bytes_left if charge else (PAST_BYTES if probe_limit is None else probe_limit)
        if limit <= 0:
            # A spent budget proves a complete scan only at the end of the file.
            if stream.read(1):
                raise ScanStopped
            return None
        line = stream.readline(limit)
        if charge:
            self.bytes_left -= len(line)
        self.check()
        if not line:
            return None
        if not line.endswith(b"\n"):
            if charge and self.bytes_left == 0:
                raise ScanStopped
            raise ValueError("Incomplete session record.")
        record = json.loads(line)
        self.check()
        # Valid JSON of another shape would fail later with an error outside
        # the per-log handling, ending the whole search for one damaged log.
        if not isinstance(record, dict) or not isinstance(record.get("data"), dict):
            raise ValueError("Expected a session record object.")
        return record


def past_projection(record: dict) -> str:
    """Project a record for past recall. A damaged log fails here as unreadable.

    The scrub replaces configured credentials with str.replace, which would
    otherwise raise an error the per-log handling does not expect.
    """
    text = record_text(record, tool_output=False)
    if not isinstance(text, str):
        raise ValueError("Expected text in a session record.")
    return text


def past_text(record: dict, scrub) -> str:
    return scrub(past_projection(record))


def _project(started: dict) -> str | None:
    if isinstance(identity := started.get("project_identity"), str):
        return identity
    if isinstance(directory := started.get("workdir"), str):
        path = Path(directory)
        if path.is_absolute() and path.is_dir():
            return str(project_identity(path))
    return None


def _candidates(path: Path, budget: ScanBudget) -> list[Path]:
    """Other logs, most recently written first, so the budget reaches recent work first.

    Start time does not order or limit them: a resumed session must also see
    sessions opened after it first started.
    """
    entries = []
    with os.scandir(path.parent) as directory:
        for entry in directory:
            budget.check()
            if (entry.name != path.name and entry.name.endswith(".jsonl") and entry.is_file(follow_symlinks=False)
                    and not is_hidden(path.parent / entry.name)):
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


def _scan_one(stream, first: dict, query: str, budget: ScanBudget, project: str, scrub) -> tuple[Hits, bool]:
    hits = Hits()
    trust = HistoryTrust()
    identifier = first["session_id"]
    record = first
    while record is not None:
        trust.advance(record["event"], record["data"])
        if excerpt := matching_excerpt(past_text(record, scrub), query):
            hits.add(f"Project {scrub(project)}\nSession {identifier}, sequence {record['sequence']}", excerpt[1])
        record = budget.read_record(stream)
    return hits, trust.untrusted


def search_past(path: Path, query: str, report_untrusted, *, scope="project", scrub=None) -> str:
    """Return only sessions checked through EOF, so a late marker cannot be missed."""
    budget = ScanBudget(monotonic() + PAST_SECONDS, PAST_BYTES)
    if scrub is None:
        from ..core.memory_privacy import redact_memory
        scrub = redact_memory
    hits = Hits()
    checked = searched = skipped = unreadable = 0
    stopped = False
    try:
        with _open_history(path) as current:
            first = budget.read_record(current, charge=False)
        if first is None or first.get("event") != "session.started" or (project := _project(first["data"])) is None:
            return hits.result("Project history is unavailable for this session.")
        own = first["session_id"]
        for candidate in _candidates(path, budget):
            checked += 1
            try:
                # A session still being written can end in a partial record.
                # It counts as unreadable like any other incomplete log.
                with _open_history(candidate) as stream:
                    row = budget.read_record(stream, charge=False)
                    if row is None or row.get("event") != "session.started":
                        continue
                    data = row["data"]
                    # A copy or link of this session's log under another name
                    # is still this session.
                    source = _project(data)
                    if (row["session_id"] == own or is_hidden(candidate, row["session_id"])
                            or data.get("parent_session_id") or data.get("memory_temporary")
                            or data.get("memory_dream")
                            or source is None or scope == "project" and source != project):
                        continue
                    # Skip a log that cannot fit as a whole. Its matches would
                    # be withheld after a partial scan anyway, and reading it
                    # would leave nothing for the older logs behind it.
                    if os.fstat(stream.fileno()).st_size > budget.bytes_left:
                        skipped += 1
                        continue
                    budget.bytes_left -= stream.tell()
                    results, marked = _scan_one(stream, row, query, budget, source, scrub)
                    if is_hidden(candidate, row["session_id"]):
                        continue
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
    label = "project" if scope == "project" else "cross-project"
    progress = (f"Searched {searched} prior {label} sessions and skipped {skipped} larger than the remaining byte "
                f"budget; checked {checked} logs and read {PAST_BYTES - budget.bytes_left:,} bytes of {label} logs.")
    if unreadable:
        progress += f" {unreadable} logs could not be read."
    if stopped:
        progress += " The scan budget was reached."
    return hits.result(progress)
