"""Project the append-only security history into a read-only terminal view."""

from collections import deque
from pathlib import Path

from ..core.sessions import ResumeError, _records
from ..safety.outbound_policy import Destination


def _text(value, fallback="unknown") -> str:
    """Keep saved fields on one line and away from terminal control sequences."""
    if not isinstance(value, str) or not value:
        return fallback
    return ascii(value[:300])[1:-1]


def audit_rows(path: Path, limit: int) -> tuple[str, ...]:
    """Read only the current log and keep a bounded tail of safe event summaries."""
    entries = deque(maxlen=limit)
    active = {}
    with path.open("rb") as stream:
        for row in _records(stream):
            event, data = row["event"], row["data"]
            call = _text(data.get("call_id"), "unknown call")
            prefix = f"#{row['sequence']} {call}"
            if event == "turn.started":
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
                if isinstance(data.get("failure"), str):
                    entries.append(f"{prefix} · {name} · {_text(data['failure'])}")
            elif event == "security.context_marked":
                entries.append(f"{prefix} · context marked untrusted ({_text(data.get('source'))})")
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
    return tuple(entries)


def audit(session, args: str) -> None:
    """Display the current session's history without cycling its live grants."""
    value = args.strip()
    if value and (not value.isascii() or not value.isdecimal() or len(value) > 3 or not 1 <= int(value) <= 100):
        session.display.error("Use /audit [1–100].")
        return
    try:
        entries = audit_rows(session.log.path, int(value) if value else 25)
    except (OSError, ResumeError):
        session.display.error("Could not read this session’s security history.")
        return
    session.display.notice("Security history only. Previous approvals do not grant access.")
    for entry in entries:
        session.display.notice(entry)
    if not entries:
        session.display.notice("No security decisions recorded.")
