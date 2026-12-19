"""PII detection and redaction.

Used in three places (defence in depth):
  1. In request handlers, before any value becomes a span attribute or log line.
  2. In a wrapping span exporter / logging filter, as an in-process safety net.
  3. In the OTel Collector (transform processor), as the last line of defence.

Entity labels are a small fixed enum so they are safe as metric labels.
"""

from __future__ import annotations

import re
from collections import Counter

# Order matters: emails first (they can contain digits), then PAN, then
# Aadhaar-like 12 digit IDs, then phone numbers.
_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("email", re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")),
    ("pan", re.compile(r"(?<![A-Za-z0-9])[A-Z]{5}[0-9]{4}[A-Z](?![A-Za-z0-9])")),
    ("aadhaar", re.compile(r"(?<![\w+])[2-9]\d{3}[\s-]?\d{4}[\s-]?\d{4}(?![\w])")),
    (
        "phone",
        re.compile(
            r"(?<![\w+])"
            r"(?:\+?\d{1,3}[\s-]?)?"  # optional country code (+91, +1)
            r"(?:[6-9]\d{4}[\s-]?\d{5}"  # Indian mobile, 10 digits starting 6-9
            r"|\(?\d{3}\)?[\s-]?\d{3}[\s-]?\d{4})"  # NANP style 202-555-0147
            r"(?![\w])"
        ),
    ),
]

ENTITIES = tuple(name for name, _ in _PATTERNS)


def redact(text: str) -> tuple[str, Counter[str]]:
    """Return (redacted_text, counts_by_entity)."""
    counts: Counter[str] = Counter()
    if not text:
        return text, counts

    for entity, pattern in _PATTERNS:
        text, n = pattern.subn(f"[REDACTED_{entity.upper()}]", text)
        if n:
            counts[entity] += n
    return text, counts


def scrub(text: str) -> str:
    """Redact and drop the counts."""
    return redact(text)[0]


def contains_pii(text: str) -> bool:
    return any(p.search(text) for _, p in _PATTERNS)
