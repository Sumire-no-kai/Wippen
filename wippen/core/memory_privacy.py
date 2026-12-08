"""Scrub private text before it enters memory's derived stores or results."""

import re

from .saved_outputs import redact_text


REDACTED = "[credential removed]"
# Recognizable prefixes of provider tokens, JWTs, the password in a URL's
# user information, and assignments to credential-like names. A name must end
# in `token` to count, so `max_tokens: 4096` and `token_budget` stay readable.
# A JWT or a name is matched only from the start of its run of word
# characters and hyphens, and the run is consumed possessively. Otherwise
# every hyphen in a long run, such as a base64url blob, restarts a scan to
# the end of the run, and scrubbing 100 KB took seconds.
_SECRET = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"
    r"|\b(?:sk-[\w-]{16,}|[rs]k_(?:live|test)_\w{16,}|gh(?:p|o|u|s|r)_[\w]{16,}|github_pat_[\w]{16,}|"
    r"glpat-[\w-]{20,}|hf_[A-Za-z0-9]{30,}|npm_[A-Za-z0-9]{36,}|pypi-[\w-]{50,}|"
    r"xox[baprs]-[\w-]{12,}|(?:AKIA|ASIA)[A-Z0-9]{16}|AIza[\w-]{35})\b"
    r"|(?<![\w-])eyJ[\w-]{10,}+\.[\w-]{10,}+\.[\w-]{10,}+"
    r"|(?<=://)[^\s/:@]+:[^\s/@]+(?=@)"
    r"|(?i:\bbearer[ \t]+[\w.~+/=-]{8,})"
    r"|(?i:\bauthorization[\"']?\s*[:=]\s*[\"']?basic[ \t]+[\w+/=]{8,})"
    r"|(?i:(?<![\w-])(?:(?=[\w-]*?(?:api[-_]?key|pass(?:word|wd)|secret|access[-_]?token))[\w-]++"
    r"|[\w-]*+(?<=token))[\"']?\s*[:=]\s*)"
    r"(?:\"[^\"\n]+\"|'[^'\n]+'|[^\s,;\]}]{4,})"
)


def redact_memory(text: str, secrets: tuple[str, ...] = ()) -> str:
    """Use exact configured credentials and common token/assignment formats."""
    return _SECRET.sub(REDACTED, redact_text(text, secrets, REDACTED))
