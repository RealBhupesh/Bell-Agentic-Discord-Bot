"""Bell Presence (agentic phase 1): join a chat on its own, sparingly.

Pure logic with no Discord imports, so it is unit-tested offline.

Defaults are conservative: off everywhere until an admin enables a channel,
rate-limited per channel and per server, never replies to bots or to itself,
stays out of directed back-and-forth between people, skips opted-out members
and sensitive topics, and stores nothing from the chat (only the channel
allowlist and opt-outs).
"""

from __future__ import annotations

import json
import os
import random
import re
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

import bell_persona

STATE_FILENAME = "presence_state.json"

COOLDOWN_SECONDS = 240
HOURLY_CAP = 5
CHECK_INTERVAL_SECONDS = 45  # min gap between model checks per channel
DAILY_CAP = 40
REPLY_CHANCE = 0.30
MIN_CHARS = 20
CONTEXT_LINES = 8
REPLY_MAX_CHARS = 400
QUIET_AFTER_BOT_MESSAGES = 4  # human messages needed after Bell speaks
DIRECTED_WINDOW_SECONDS = 45

SENSITIVE_RE = re.compile(
    r"\b(suicid\w*|self[- ]?harm|kill myself|end my life|depress\w*|anxiety|panic attack|"
    r"abus\w+|assault\w*|rape\w*|cancer|hospital|funeral|passed away|died|death|"
    r"divorce|breakup|broke up|miscarriage|therap\w+|lawsuit|police|arrest\w*|"
    r"overdose|addict\w*|diagnos\w+)\b",
    re.IGNORECASE,
)
URL_RE = re.compile(r"https?://\S+|www\.\S+", re.IGNORECASE)
MENTION_RE = re.compile(r"<@!?(\d+)>")

SYSTEM_PROMPT = (
    "You are Bell, a member of a friends' Discord server, reading the chat. "
    "Decide whether to join in unprompted. Join only if you have something "
    "short, genuinely funny, helpful or on-topic to add; otherwise stay "
    "silent. Never answer a message that was clearly meant for someone else, "
    "never lecture, never repeat what was already said, never start drama, "
    "and never mention that you are deciding or that you read the chat. "
    "Reply with STRICT JSON only: {\"reply\": true|false, \"text\": \"...\"}. "
    "When reply is false, text must be empty. Keep text under 60 words."
)


@dataclass
class ChatLine:
    author_id: int
    author_name: str
    content: str
    created_at: float
    is_bot: bool = False
    reply_to_author_id: int | None = None
    mention_ids: tuple[int, ...] = ()


def clean(text: str) -> str:
    text = MENTION_RE.sub("@someone", text or "")
    text = URL_RE.sub("", text)
    return re.sub(r"\s+", " ", text).strip()


def worth_considering(text: str) -> bool:
    cleaned = clean(text)
    if len(cleaned) < MIN_CHARS:
        return False
    if len(re.findall(r"[A-Za-z\u0900-\u097F]", cleaned)) < MIN_CHARS // 2:
        return False
    return not SENSITIVE_RE.search(cleaned) and not bell_persona.is_crisis(cleaned)


def is_directed_exchange(lines: list[ChatLine], bot_id: int) -> bool:
    """True when the latest message is part of a person-to-person exchange."""
    if not lines:
        return False
    last = lines[-1]
    others = {m for m in last.mention_ids if m != bot_id}
    if others or (last.reply_to_author_id not in (None, bot_id, last.author_id)):
        return True
    # Two humans trading messages quickly: someone else spoke just before and
    # the one before that was the current author again.
    humans = [l for l in lines if not l.is_bot]
    if len(humans) >= 3:
        a, b, c = humans[-3], humans[-2], humans[-1]
        if a.author_id == c.author_id != b.author_id and c.created_at - a.created_at <= DIRECTED_WINDOW_SECONDS:
            return True
    return False


def build_messages(lines: list[ChatLine], system: str) -> list[dict[str, str]]:
    shown = [l for l in lines[-CONTEXT_LINES:]]
    body = "\n".join(
        f"{l.author_name}{' (bot)' if l.is_bot else ''}: {clean(l.content)[:240]}"
        for l in shown
        if clean(l.content)
    )
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": f"Recent chat, oldest first:\n{body}\n\nReturn the JSON now."},
    ]


def parse_decision(raw: str) -> tuple[bool, str]:
    text = (raw or "").strip()
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end <= start:
        return False, ""
    try:
        data = json.loads(text[start : end + 1])
    except ValueError:
        return False, ""
    if not isinstance(data, dict) or data.get("reply") is not True:
        return False, ""
    reply = re.sub(r"\s+", " ", str(data.get("text") or "")).strip()
    if not reply:
        return False, ""
    return True, reply[:REPLY_MAX_CHARS]


def vet_reply(text: str) -> str | None:
    """The reply if it passes the persona's hard limits, else None (stay silent)."""
    ok, _ = bell_persona.check_reply(text)
    if not ok or "@everyone" in text or "@here" in text:
        return None
    return text


def effective_level(guild_level: str, max_level: str) -> str:
    """Unprompted replies never go above max_level (default light)."""
    order = {"off": 0, "light": 1, "roast": 2}
    guild = bell_persona.normalize_level(guild_level) or bell_persona.DEFAULT_LEVEL
    cap = bell_persona.normalize_level(max_level) or "light"
    return guild if order[guild] <= order[cap] else cap


class PresenceGate:
    """Cooldown, hourly and daily caps. Injectable clock and rng for tests."""

    def __init__(
        self,
        cooldown: float = COOLDOWN_SECONDS,
        hourly_cap: int = HOURLY_CAP,
        daily_cap: int = DAILY_CAP,
        chance: float = REPLY_CHANCE,
        now: Callable[[], float] | None = None,
        today: Callable[[], str] | None = None,
        rng: Callable[[], float] | None = None,
    ):
        self.cooldown = cooldown
        self.hourly_cap = hourly_cap
        self.daily_cap = daily_cap
        self.chance = chance
        self.now = now or time.monotonic
        self.today = today or (lambda: datetime.now(timezone.utc).strftime("%Y-%m-%d"))
        self.rng = rng or random.random
        self._channel_times: dict[int, list[float]] = {}
        self._daily: dict[tuple[int, str], int] = {}
        self._human_since_bot: dict[int, int] = {}
        self._last_check: dict[int, float] = {}

    def note_human_message(self, channel_id: int) -> None:
        self._human_since_bot[channel_id] = self._human_since_bot.get(channel_id, QUIET_AFTER_BOT_MESSAGES) + 1

    def note_bot_message(self, channel_id: int) -> None:
        self._human_since_bot[channel_id] = 0

    def allowed(self, guild_id: int, channel_id: int) -> str | None:
        """None if a reply may be considered, else the reason (for tests/logs)."""
        last_check = self._last_check.get(channel_id)
        if last_check is not None and self.now() - last_check < CHECK_INTERVAL_SECONDS:
            return "checked recently"
        times = [t for t in self._channel_times.get(channel_id, []) if self.now() - t < 3600]
        self._channel_times[channel_id] = times
        if times and self.now() - times[-1] < self.cooldown:
            return "cooldown"
        if len(times) >= self.hourly_cap:
            return "hourly cap"
        if self._daily.get((guild_id, self.today()), 0) >= self.daily_cap:
            return "daily cap"
        if self._human_since_bot.get(channel_id, QUIET_AFTER_BOT_MESSAGES) < QUIET_AFTER_BOT_MESSAGES:
            return "recently spoke"
        return None

    def record_check(self, channel_id: int) -> None:
        self._last_check[channel_id] = self.now()

    def roll(self) -> bool:
        return self.rng() < self.chance

    def record(self, guild_id: int, channel_id: int) -> None:
        self._channel_times.setdefault(channel_id, []).append(self.now())
        key = (guild_id, self.today())
        self._daily[key] = self._daily.get(key, 0) + 1
        for stale in [k for k in self._daily if k[1] != self.today()]:
            del self._daily[stale]
        self.note_bot_message(channel_id)


@dataclass
class PresenceState:
    """Enabled channels and opt-outs. No chat content is ever stored."""

    path: Path
    data: dict = field(default_factory=lambda: {"channels": {}, "opt_out": {}})

    def __post_init__(self) -> None:
        self.path = Path(self.path)
        try:
            loaded = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if isinstance(loaded, dict):
            for key in ("channels", "opt_out"):
                raw = loaded.get(key)
                if isinstance(raw, dict):
                    self.data[key] = {
                        str(k): sorted({int(u) for u in v if isinstance(u, int)})
                        for k, v in raw.items()
                        if isinstance(v, list)
                    }

    def _save(self) -> bool:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=self.path.parent, suffix=".tmp")
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(self.data, handle, indent=2)
            os.replace(tmp, self.path)
            return True
        except OSError:
            return False

    def channel_enabled(self, guild_id: int, channel_id: int) -> bool:
        return channel_id in self.data["channels"].get(str(guild_id), [])

    def channels(self, guild_id: int) -> list[int]:
        return list(self.data["channels"].get(str(guild_id), []))

    def set_channel(self, guild_id: int, channel_id: int, on: bool) -> bool:
        ids = set(self.channels(guild_id))
        ids.add(channel_id) if on else ids.discard(channel_id)
        self.data["channels"][str(guild_id)] = sorted(ids)
        return self._save()

    def opted_out(self, guild_id: int, user_id: int) -> bool:
        return user_id in self.data["opt_out"].get(str(guild_id), [])

    def set_opt_out(self, guild_id: int, user_id: int, value: bool) -> bool:
        users = set(self.data["opt_out"].get(str(guild_id), []))
        users.add(user_id) if value else users.discard(user_id)
        self.data["opt_out"][str(guild_id)] = sorted(users)
        return self._save()
