"""Scrub private text before it enters memory's derived stores or results."""

import re

from .saved_outputs import redact_text


REDACTED = "[credential removed]"
_SECRET = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"
    r"|\b(?:sk-[\w-]{16,}|gh(?:p|o|u|s|r)_[\w]{16,}|github_pat_[\w]{16,}|"
    r"xox[baprs]-[\w-]{12,}|AKIA[A-Z0-9]{16}|AIza[\w-]{35})\b"
    r"|(?i:\bbearer[ \t]+[\w.~+/=-]{8,})"
    r"|(?i:\b[\w-]*(?:api[-_]?key|password|secret|access[-_]?token)[\w-]*[\"']?\s*[:=]\s*)"
    r"(?:\"[^\"\n]+\"|'[^'\n]+'|[^\s,;\]}]{4,})"
)


def redact_memory(text: str, secrets: tuple[str, ...] = ()) -> str:
    """Use exact configured credentials and common token/assignment formats."""
    return _SECRET.sub(REDACTED, redact_text(text, secrets, REDACTED))
