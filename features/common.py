"""Pure helpers shared by the feature cogs (no Discord state needed)."""

from __future__ import annotations

import re
from datetime import timedelta

_DURATION_UNITS = {
    "s": 1,
    "sec": 1,
    "m": 60,
    "min": 60,
    "h": 3600,
    "hr": 3600,
    "d": 86400,
    "w": 604800,
    "mo": 2592000,
    "y": 31536000,
}
_DURATION_RE = re.compile(r"(\d+)\s*(mo|min|sec|hr|s|m|h|d|w|y)", re.IGNORECASE)


def parse_duration(text: str) -> int | None:
    """Parse ``1d12h``, ``30m``, ``2w`` into seconds. Returns None if invalid."""
    cleaned = (text or "").strip().lower().replace(" ", "")
    if not cleaned:
        return None
    if cleaned.isdigit():
        return int(cleaned) * 60  # bare number = minutes
    pos = 0
    total = 0
    for match in _DURATION_RE.finditer(cleaned):
        if match.start() != pos:
            return None
        total += int(match.group(1)) * _DURATION_UNITS[match.group(2).lower()]
        pos = match.end()
    if pos != len(cleaned) or total <= 0:
        return None
    return total


def format_duration(seconds: float) -> str:
    seconds = int(max(0, seconds))
    if seconds < 60:
        return f"{seconds}s"
    parts = []
    delta = timedelta(seconds=seconds)
    days, rem = delta.days, delta.seconds
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    if days:
        parts.append(f"{days}d")
    if hours:
        parts.append(f"{hours}h")
    if minutes and not days:
        parts.append(f"{minutes}m")
    return " ".join(parts) or "0m"


def truncate(text: str, limit: int) -> str:
    text = text or ""
    return text if len(text) <= limit else text[: max(0, limit - 1)] + "…"


def slugify(text: str, limit: int = 32) -> str:
    slug = re.sub(r"[^a-z0-9-]+", "-", (text or "").lower()).strip("-")
    slug = re.sub(r"-{2,}", "-", slug)
    return slug[:limit] or "x"
