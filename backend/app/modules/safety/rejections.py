"""Who refused an email: our own provider, the recipient's server, or nobody there.

One table decides it for both the SMTP send path (a refusal at send time) and
delivery-status notifications found during reply sync (a refusal afterwards):

* SENDER_BLOCKED   our own provider refuses our account or message. The mailbox
                   is held until a person releases it, the message goes back in
                   the queue, nobody is suppressed.
* SENDING_LIMIT    our own provider's daily sending limit (5.4.5). Temporary: the
                   mailbox stops and resumes by itself after a cooldown
                   (safety/limits.py); the message goes back in the queue.
* RECIPIENT_POLICY the recipient's server refuses by its own policy. The
                   mailbox is NOT held for one; this person's sequence stops and
                   it counts in the bounce rate.
* BAD_RECIPIENT    the address does not exist. Suppressed, as before.
* UNCLEAR          nothing above matched. Handled as before for the recipient;
                   on its own it never holds a mailbox (see the streak rule in
                   safety/blocks.py).

Text first, then the enhanced status code, then (for a DSN) whether a remote
server answered. 5.7.x alone is NOT a sender block: many recipient servers use it.
Add a pattern here, never elsewhere in the code.
"""

from __future__ import annotations

import re
from enum import StrEnum


class Rejection(StrEnum):
    SENDER_BLOCKED = "SENDER_BLOCKED"
    SENDING_LIMIT = "SENDING_LIMIT"
    RECIPIENT_POLICY = "RECIPIENT_POLICY"
    BAD_RECIPIENT = "BAD_RECIPIENT"
    UNCLEAR = "UNCLEAR"


# (class, case-insensitive regex, a real text it was taken from). Checked in this
# order; the first match wins, so the most specific evidence comes first.
REJECTION_PATTERNS: tuple[tuple[Rejection, str, str], ...] = (
    (
        Rejection.SENDER_BLOCKED,
        r"support\.google\.com/mail/(?:answer/|\?p=)69585",
        "550 5.7.1 Message rejected. ... https://support.google.com/mail/answer/69585",
    ),
    (
        Rejection.SENDING_LIMIT,
        r"daily user sending limit exceeded|sending (?:quota|limit)s? exceeded",
        "550 5.4.5 Daily user sending limit exceeded.",
    ),
    (
        Rejection.BAD_RECIPIENT,
        r"unknown user(?: or alias)?|user unknown",
        "550 5.1.1 Unknown user or alias",
    ),
    (
        Rejection.BAD_RECIPIENT,
        r"no such (?:person|user|recipient|mailbox)",
        "550 5.1.1 No such person at this address",
    ),
    (
        Rejection.BAD_RECIPIENT,
        r"#5\.1\.\d+\s+address rejected",
        "550 #5.1.0 Address rejected.",
    ),
    (
        Rejection.BAD_RECIPIENT,
        r"(?:address|mailbox|user|recipient) (?:does not|doesn't) exist",
        "550 5.1.1 The email account that you tried to reach does not exist",
    ),
    (
        Rejection.RECIPIENT_POLICY,
        r"organi[sz]ation(?:al|'s)? policy",
        "550 5.7.1 Message rejected by organization policy",
    ),
    (
        Rejection.RECIPIENT_POLICY,
        r"\bXGEMAIL_\d{4}\b",
        "550 5.7.1 XGEMAIL_0011 Command rejected",
    ),
    (
        Rejection.RECIPIENT_POLICY,
        r"\baccess denied\b",
        "550 5.7.1 Access denied",
    ),
    (
        Rejection.RECIPIENT_POLICY,
        r"UnifiedGroupAgent",
        "550 5.7.1 ... UnifiedGroupAgent; Delivery restriction check failed",
    ),
    (
        Rejection.RECIPIENT_POLICY,
        r"\b550[ -](?:#?5\.\d{1,3}\.\d{1,3}\s+)?blocked\b",
        "550 blocked",
    ),
)

# Enhanced status code prefixes, used only when no text pattern matched.
REJECTION_CODES: tuple[tuple[str, Rejection], ...] = (
    ("5.4.5", Rejection.SENDING_LIMIT),
    ("5.1.", Rejection.BAD_RECIPIENT),
)

_COMPILED = tuple(
    (cls, re.compile(pattern, re.IGNORECASE)) for cls, pattern, _ in REJECTION_PATTERNS
)
_ENHANCED_RE = re.compile(r"(?<![\d.])([245]\.\d{1,3}\.\d{1,3})(?![\d.])")

MAX_RESPONSE_CHARS = 2000
# Postgres text refuses NUL; other control characters only garble the UI.
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_SECRET_RE = re.compile(
    r"(?i)\b(password|passwd|pwd|token|secret|api[_-]?key)\b\s*[:=]\s*\S+"
)


def enhanced_status(text: str | None) -> str | None:
    """The first RFC 3463 status code (e.g. 5.7.1) in a server's text."""
    found = _ENHANCED_RE.search(text or "")
    return found.group(1) if found else None


def classify_rejection(
    text: str | None,
    status_code: str | None = None,
    *,
    remote_mta: str | None = None,
) -> Rejection:
    """Classify one refusal. `text` is the server's own words, `status_code` the
    enhanced code when known separately, `remote_mta` the DSN's Remote-MTA (a
    remote server answered, so a bare 5.7.x is the recipient side's policy)."""
    body = text or ""
    for cls, pattern in _COMPILED:
        if pattern.search(body):
            return cls
    code = status_code or enhanced_status(body)
    if code:
        for prefix, cls in REJECTION_CODES:
            if code.startswith(prefix):
                return cls
        if code.startswith("5.7.") and remote_mta:
            return Rejection.RECIPIENT_POLICY
    return Rejection.UNCLEAR


def safe_response_text(text: str | bytes | None) -> str | None:
    """A server reply fit to store and show: one line, bounded, no credentials."""
    if text is None:
        return None
    if isinstance(text, bytes):
        text = text.decode("utf-8", errors="replace")
    text = _CONTROL_RE.sub(" ", text)
    cleaned = " ".join(_SECRET_RE.sub(r"\1=[redacted]", text).split())
    return cleaned[:MAX_RESPONSE_CHARS] or None
