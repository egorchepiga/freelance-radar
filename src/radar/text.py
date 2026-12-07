"""Small text helpers shared by collectors and normalizers."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from functools import lru_cache

from selectolax.lexbor import LexborHTMLParser

_BLOCK_BREAK = re.compile(r"(?i)<br\s*/?>|</(?:p|div|li|h[1-6]|tr|ul|ol|blockquote)>")
_SPACES = re.compile(r"[ \t ]+")
_BLANK_LINES = re.compile(r"\n\s*\n\s*\n+")


def html_to_text(html: str) -> str:
    """Strip tags, keep line structure, collapse whitespace."""
    if not html:
        return ""
    marked = _BLOCK_BREAK.sub("\n", html)
    body = LexborHTMLParser(f"<body>{marked}</body>").body
    text = body.text(deep=True, separator="", strip=False) if body is not None else marked
    lines = (_SPACES.sub(" ", line).strip() for line in text.splitlines())
    return _BLANK_LINES.sub("\n\n", "\n".join(lines)).strip()


_TZ_WITH_SPACE = re.compile(r"\s+([+-]\d{2}:?\d{2})$")


def parse_datetime(value: str | None) -> datetime | None:
    """Parse ISO 8601 (with or without a space before the offset) or RFC 2822 dates.

    Naive results are assumed to be UTC. Unparseable input returns None.
    """
    if not value:
        return None
    raw = value.strip()
    candidates = [raw, _TZ_WITH_SPACE.sub(r"\1", raw), raw.replace("Z", "+00:00")]
    for candidate in candidates:
        try:
            parsed = datetime.fromisoformat(candidate)
        except ValueError:
            continue
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    try:
        parsed = parsedate_to_datetime(raw)
    except (TypeError, ValueError, IndexError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


@lru_cache(maxsize=4096)
def keyword_pattern(keyword: str) -> re.Pattern[str]:
    """Case-insensitive whole-word match that also works for C++, CI/CD, 24/7 and ₽.

    Boundaries are only enforced on sides where the keyword itself starts or ends
    with a word character, so "₽" still matches "280000₽".
    """
    kw = keyword.strip()
    before = r"(?<![\w])" if kw[:1].isalnum() or kw[:1] == "_" else ""
    after = r"(?![\w])" if kw[-1:].isalnum() or kw[-1:] == "_" else ""
    return re.compile(f"{before}{re.escape(kw)}{after}", re.IGNORECASE)


def find_keywords(text: str, keywords: list[str]) -> list[str]:
    """Return the keywords (as configured) that occur in ``text``, in config order."""
    return [kw for kw in keywords if kw.strip() and keyword_pattern(kw).search(text)]
