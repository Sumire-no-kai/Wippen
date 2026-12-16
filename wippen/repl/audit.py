"""Project the append-only security history into a read-only terminal view."""

from collections import deque
from pathlib import Path
import re

from ..core.cost import SessionCost
from ..core.sessions import ResumeError, _records
from ..safety.outbound_policy import Destination

# Exit statuses and timeouts describe the command, not a security decision.
# The log keeps them, but ordinary failures such as a grep without a match
# would crowd decisions out of a short view.
COMMAND_OUTCOMES = frozenset({"command_failed", "command_timeout"})
# The command's output named an OS permission error. The sandbox is the likely
# cause, but the log cannot show which rule, so the view does not claim one.
FAILURE_TEXT = {"permission_denied": "the command failed with an OS permission error inside the sandbox"}
SESSION_ID = re.compile(r"[0-9a-f]{32}")


def _text(value, fallback="unknown") -> str:
    """Keep saved fields on one line and away from terminal control sequences."""
    if not isinstance(value, str) or not value:
        return fallback
    return ascii(value[:300])[1:-1]


def audit_rows(path: Path, limit: int | None, *, allow_partial: bool = False) -> tuple[str, ...]:
    """Keep a bounded tail of safe summaries from this log and the child logs it links."""
    entries = deque(maxlen=limit)
    _project(path, entries, {}, allow_partial=allow_partial)
    return tuple(entries)


def _project(path: Path, entries: deque, shown: dict[str, int], parent: str | None = None, lineage: str = "",
             *, allow_partial: bool = False) -> None:
    """Add one log's decisions, with each linked child's decisions where the parent linked it.

    Child logs sit beside the parent's log, as resume finds them. `shown`
    holds the last sequence read from each log, so a follow-up run of the same
    child adds only its new records. A child without a finished record is read
    to its end at its first link.
    """
    label = f"child {lineage} " if lineage else ""
    active = {}
    with path.open("rb") as stream:
        lines = (line for line in stream if line.endswith(b"\n")) if allow_partial else stream
        for row in _records(lines):
            event, data, session_id = row["event"], row["data"], row["session_id"]
            # Follow a link only to the child that names this parent, as resume does.
            if row["sequence"] == 1 and parent is not None and (
                    event != "session.started" or session_id != path.stem
                    or data.get("parent_session_id") != parent):
                raise ResumeError("This session did not start that child.")
            if row["sequence"] <= shown.get(session_id, 0):
                continue
            shown[session_id] = row["sequence"]
            call = _text(data.get("call_id"), "unknown call")
            prefix = f"{label}#{row['sequence']} {call}"
            if event == "session.started" and isinstance(data.get("container_trusted"), str):
                entries.append(f"{label}#{row['sequence']} · container-trusted mode ({_text(data['container_trusted'])})")
            elif event == "turn.started":
                active.clear()
            elif event == "tool.started":
                active[call] = _text(data.get("name"), "tool")
            elif event == "tool.approval":
                name = _text(data.get("name"), active.get(call, "tool"))
                decision = "allowed" if data.get("approved") is True else "denied"
                by = _text(data.get("by"))
                source = _text(data.get("source"), "legacy")
                resource = f" · {_text(data['resource'])}" if isinstance(data.get("resource"), str) else ""
                detail = " · read-only workspace" if data.get("reason") == "Path is in a read-only workspace directory." else ""
                operation = f" · {_text(data['operation'])}" if isinstance(data.get("operation"), str) else ""
                entries.append(f"{prefix} · {name}{resource}{operation} · {decision} by {by} ({source}){detail}")
            elif event == "tool.finished":
                name = _text(data.get("name"), active.pop(call, "tool"))
                failure = data.get("failure")
                if isinstance(failure, str) and failure not in COMMAND_OUTCOMES:
                    entries.append(f"{prefix} · {name} · {FAILURE_TEXT.get(failure) or _text(failure)}")
            elif event == "security.context_marked":
                entries.append(f"{prefix} · context marked untrusted ({_text(data.get('source'))})")
            elif event == "memory.dreamed":
                cost = SessionCost.from_record(data.get("cost"))
                dropped = data.get("dropped_candidates")
                dropped = f" · {dropped} invalid candidates dropped" if type(dropped) is int and dropped > 0 else ""
                entries.append(f"{label}#{row['sequence']} · dreaming {_text(data.get('status'))}{dropped} · "
                               f"USD {cost.known_usd} known · {cost.unpriced_calls} unpriced")
            elif event == "hook.finished":
                failure = f" ({_text(data['failure'])})" if isinstance(data.get("failure"), str) else ""
                entries.append(f"{prefix} · hook {_text(data.get('name'))} · {_text(data.get('outcome'))}{failure}")
            elif event == "network.connection":
                try:
                    endpoint = str(Destination(data["host"], data["port"]))
                except (KeyError, TypeError, ValueError, AttributeError):
                    endpoint = "unknown endpoint"
                by = _text(data.get("by"), "unknown actor")
                entries.append(f"{prefix} · {endpoint} · {_text(data.get('outcome'))} by {by}")
            elif event == "subagent.linked":
                child = data.get("child_session_id")
                if isinstance(child, str) and SESSION_ID.fullmatch(child):
                    nested = f"{lineage}/{child[:8]}" if lineage else child[:8]
                    try:
                        _project(path.with_name(f"{child}.jsonl"), entries, shown, session_id, nested,
                                 allow_partial=allow_partial)
                    except (OSError, ResumeError):
                        entries.append(f"{prefix} · child {nested} · history could not be read")
            elif event == "session.finished" and parent is not None:
                # One link reports one child run, which ends here. A later
                # follow-up link continues with the next run.
                return


def audit(session, args: str) -> None:
    """Display the current session's history without cycling its live grants."""
    value = args.strip()
    if value == "dream":
        dream = getattr(session, "dream_run", None)
        if dream is None or session.memory_temporary:
            session.display.notice("There is no dreaming run to audit in this session.")
            return
        try:
            entries = audit_rows(dream.log.path, 25, allow_partial=True)
        except (OSError, ResumeError):
            entries = ()
        for entry in entries:
            session.display.notice(entry)
        if not entries:
            session.display.notice(f"Dreaming is {dream.status}; no result has been recorded yet.")
        return
    if value and (not value.isascii() or not value.isdecimal() or len(value) > 3 or not 1 <= int(value) <= 100):
        session.display.error("Use /audit [1–100].")
        return
    try:
        entries = audit_rows(session.log.path, int(value) if value else 25)
    except (OSError, ResumeError):
        session.display.error("Could not read this session’s security history.")
        return
    session.display.notice(
        "Security decisions from this session and its child sessions. Command timeouts and exit failures "
        "are left out unless a confined command reported an OS permission error. Previous approvals do not grant access."
    )
    for entry in entries:
        session.display.notice(entry)
    if not entries:
        session.display.notice("No security decisions recorded.")
