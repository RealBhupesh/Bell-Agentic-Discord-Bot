"""/crush: a playful guess at who a member talks to most, from chat history.

Pure logic with no Discord imports, so it is unit-tested offline.

Privacy design (the bot owner accepted the Discord Developer Policy risk of
profiling; these are the protections that remain):
- history is a local string for the length of one request, never written to
  disk or logged;
- the model sees pseudonyms (Member A, B, ...) and cleaned text, not names,
  ids, links, emails, phone numbers or raw mentions;
- who the target talks to most is counted locally, not decided by the model;
- opted-out members (/nocrush) are excluded before anything is read.
"""

from __future__ import annotations

import json
import math
import time
import re
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable

from bell_state import OptOutSettings

# Groq free tier for openai/gpt-oss-120b: 30 req/min, 1K req/day, 8K tok/min,
# 200K tok/day. One request must stay well under the per-minute token limit,
# reasoning tokens included.
CHARS_PER_TOKEN = 4
INPUT_TOKEN_BUDGET = 5000
OUTPUT_TOKEN_CAP = 1400
ADJACENT_SECONDS = 180
MAX_PARTNERS_SHOWN = 3
CONFIDENCE_FLOOR = 0.45
COOLDOWN_SECONDS = 600
DEFAULT_DAILY_CAP = 20

NOTICE = (
    "**/crush is enabled here.** `/crush @member` reads that member's past chat "
    "messages with an AI model (Groq, openai/gpt-oss-120b) and makes a playful "
    "guess about who they talk to most and what the chemistry looks like. "
    "Nothing is stored after the answer, and it is a guess from chat patterns, "
    "not a fact. Don't want to be part of it? Use `/nocrush` and Bell will skip "
    "you completely (`/crushme` undoes it)."
)
DISCLAIMER = (
    "Just a playful guess from chat patterns, not anyone's real feelings. "
    "`/nocrush` opts you out."
)
UNKNOWN_GENDER = "gender unknown (no gender role set), skipped"

SYSTEM_PROMPT = (
    "You write a short, playful read-out about how one Discord member (the Target) "
    "chats with the people around them, for a friends' server. You are given a "
    "chat excerpt with pseudonyms and counts of who the Target interacts with. "
    "Rules: use only the excerpt; do not infer or mention gender, orientation, "
    "age, religion, health, ethnicity or any protected trait; do not claim to "
    "know anyone's feelings; keep it light, kind in tone and teasing at most; "
    "never quote private details such as contact info. Return STRICT JSON only "
    'with keys: "chemistry" (<=60 words, playful), "vibe_tags" (<=4 short '
    'strings), "guess" (the pseudonym of the likely crush, or "none"), '
    '"confidence" (0 to 1). If the excerpt has no clear signal, use "none".'
)

URL_RE = re.compile(r"https?://\S+|www\.\S+", re.IGNORECASE)
EMAIL_RE = re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b")
PHONE_RE = re.compile(r"(?<!\w)\+?\d[\d\s().-]{7,}\d(?!\w)")
MENTION_RE = re.compile(r"<@!?(\d{1,25})>")
LONG_ID_RE = re.compile(r"\d{15,}")
LABEL_RE = re.compile(r"\b(?:Target|Member (?:[A-Z]|\d+))\b", re.IGNORECASE)
OTHER_MARKUP_RE = re.compile(r"<(?:@&|#|a?:\w+:)\d*>?")


@dataclass
class Msg:
    id: int
    channel_id: int
    author_id: int
    content: str
    created_at: float
    reply_to_author_id: int | None = None
    mention_ids: tuple[int, ...] = ()
    is_bot: bool = False


def clean_text(text: str, names: dict[int, str] | None = None) -> str:
    """Remove links, contact info and raw ids; swap known mentions to pseudonyms."""
    names = names or {}
    text = MENTION_RE.sub(lambda m: "@" + names.get(int(m.group(1)), "someone"), text or "")
    text = OTHER_MARKUP_RE.sub("", text)
    text = URL_RE.sub("", text)
    text = EMAIL_RE.sub("", text)
    text = LONG_ID_RE.sub("", PHONE_RE.sub("", text))
    return re.sub(r"\s+", " ", text).strip()


def _conversation(msgs: list[Msg], target_id: int, excluded: set[int]) -> tuple[Counter, list[Msg]]:
    """Use the same eligible, channel-local neighbours for counts and context."""
    blocked = excluded | {m.author_id for m in msgs if m.is_bot}
    counts = Counter()
    if target_id in blocked:
        return counts, []
    channels: dict[int, list[Msg]] = {}
    for msg in msgs:
        if msg.author_id not in blocked:
            channels.setdefault(msg.channel_id, []).append(msg)

    def add(uid: int | None, weight: int) -> None:
        if uid is not None and uid != target_id and uid not in blocked:
            counts[uid] += weight

    relevant = set()
    for rows in channels.values():
        rows.sort(key=lambda m: m.created_at)
        for i, msg in enumerate(rows):
            if msg.author_id != target_id:
                if msg.reply_to_author_id == target_id:
                    add(msg.author_id, 3)
                elif target_id in msg.mention_ids:
                    add(msg.author_id, 1)
                continue
            relevant.add(msg.id)
            add(msg.reply_to_author_id, 3)
            for uid in msg.mention_ids:
                add(uid, 1)
            for j in (i - 1, i + 1):
                if 0 <= j < len(rows) and abs(rows[j].created_at - msg.created_at) <= ADJACENT_SECONDS:
                    add(rows[j].author_id, 1)
                    relevant.add(rows[j].id)
    return counts, [m for m in msgs if m.id in relevant and m.author_id not in blocked]


def count_interactions(msgs: list[Msg], target_id: int, excluded: set[int]) -> Counter:
    return _conversation(msgs, target_id, excluded)[0]


def pseudonyms(ranked_ids: list[int]) -> dict[int, str]:
    """Member A, B, ... in rank order. The target is "Target"."""
    letters = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    result: dict[int, str] = {}
    for position, uid in enumerate(ranked_ids):
        suffix = letters[position] if position < len(letters) else str(position + 1)
        result[uid] = f"Member {suffix}"
    return result


def _excerpt(relevant: list[Msg], target_id: int, counts: Counter, budget: int) -> tuple[str, dict[int, str], int]:
    names = pseudonyms([uid for uid, _ in counts.most_common()])
    names[target_id] = "Target"
    kept = []
    # Spend the budget newest first. Avoid redacting older rows we never transmit.
    for msg in reversed(sorted(relevant, key=lambda m: m.created_at)):
        if msg.author_id not in names:
            continue
        text = clean_text(msg.content, names)
        if len(text) < 2:
            continue
        line = f"{names[msg.author_id]}: {text[:300]}"
        budget -= len(line) + int(bool(kept))
        if budget < 0:
            break
        kept.append(line)
    return "\n".join(reversed(kept)), names, len(kept)


def build_history_file(
    msgs: list[Msg], target_id: int, excluded: set[int], counts: Counter, char_budget: int,
) -> tuple[str, dict[int, str], int]:
    eligible, relevant = _conversation(msgs, target_id, excluded)
    return _excerpt(relevant, target_id, counts & eligible, char_budget)


def prepare_history(msgs: list[Msg], target_id: int, excluded: set[int]) -> tuple[Counter, str, dict, int]:
    counts, relevant = _conversation(msgs, target_id, excluded)
    return counts, *_excerpt(relevant, target_id, counts, history_char_budget())


def history_char_budget() -> int:
    overhead = len(SYSTEM_PROMPT) + 900  # counts block and wrapper text
    return max(2000, INPUT_TOKEN_BUDGET * CHARS_PER_TOKEN - overhead)


def counts_block(counts: Counter, names: dict[int, str], limit: int = MAX_PARTNERS_SHOWN) -> str:
    top = counts.most_common(limit)
    if not top:
        return "Interaction counts: none found."
    return "Interaction counts (computed locally): " + ", ".join(
        f"{names[uid]} {score}" for uid, score in top if uid in names
    )


def build_messages(history_text: str, counts: Counter, names: dict[int, str]) -> list[dict[str, str]]:
    user = (
        f"{counts_block(counts, names)}\n\nChat excerpt (oldest to newest):\n"
        f"{history_text}\n\nReturn the JSON now."
    )
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": user},
    ]


def parse_model_json(raw: str) -> dict:
    text = (raw or "").strip()
    text = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.MULTILINE).strip()
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end <= start:
        return {}
    try:
        data = json.loads(text[start : end + 1])
    except (ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def _confidence(value: object) -> float:
    """Accept a fraction or percentage, rejecting non-finite and out-of-range guesses."""
    if isinstance(value, bool):
        return 0.0
    text = str(value).strip() if isinstance(value, str) else ""
    try:
        number = float(text.removesuffix("%") if text else value)
    except (ValueError, TypeError, OverflowError):
        return 0.0
    if not math.isfinite(number) or not 0 <= number <= 100:
        return 0.0
    return number / 100 if number > 1 or text.endswith("%") else number


def render_result(
    *,
    target_name: str,
    counts: Counter,
    names: dict[int, str],
    display: dict[int, str],
    model_json: dict,
    target_gender: str | None,
    gender_of: Callable[[int], str | None],
    lines_used: int,
) -> str:
    """The playful reply. Only people from the local top list can be the guess."""
    top = [uid for uid, _ in counts.most_common(MAX_PARTNERS_SHOWN)]
    out = [f"**Crush guess for {target_name}** (from {lines_used} chat lines)"]
    if not top:
        out.append("Nothing to go on: no clear conversations with anyone in the history I can read.")
        out.append(f"\n_{DISCLAIMER}_")
        return "\n".join(out)
    out.append(
        "Talks to most: "
        + ", ".join(f"{display.get(uid, 'someone')} ({counts[uid]})" for uid in top)
    )
    labels = {label.casefold(): display.get(uid, "someone") for uid, label in names.items()}
    labels["target"] = target_name

    def unmask(value: object) -> str:
        text = clean_text(value) if isinstance(value, str) else ""
        return LABEL_RE.sub(lambda m: labels.get(m[0].casefold(), "someone"), text)

    chemistry = unmask(model_json.get("chemistry"))
    if chemistry:
        out.append(f"Chemistry read: {chemistry[:500]}")
    tags = model_json.get("vibe_tags")
    if isinstance(tags, list) and tags:
        out.append("Vibe: " + ", ".join(unmask(t)[:24] for t in tags[:4]))
    guess_label = str(model_json.get("guess") or "").strip()
    confidence = _confidence(model_json.get("confidence"))
    guess_uid = next((uid for uid in top if guess_label and names.get(uid, "").lower() == guess_label.lower()), None)
    if guess_uid is not None and confidence >= CONFIDENCE_FLOOR:
        partner_gender = gender_of(guess_uid)
        if target_gender and partner_gender:
            gender_line = "opposite gender (by server roles)" if target_gender != partner_gender else "same gender (by server roles)"
        else:
            gender_line = UNKNOWN_GENDER
        out.append(
            f"Likely crush (a guess, {round(confidence * 100)}% sure): "
            f"**{display.get(guess_uid, 'someone')}**. {gender_line}."
        )
    else:
        out.append("Likely crush: no clear guess.")
    out.append(f"\n_{DISCLAIMER}_")
    return "\n".join(out)


class RateGate:
    """Per-invoker cooldown and a per-guild daily cap, with an injectable clock."""

    def __init__(
        self,
        daily_cap: int = DEFAULT_DAILY_CAP,
        cooldown: float = COOLDOWN_SECONDS,
        now: Callable[[], float] | None = None,
        today: Callable[[], str] | None = None,
    ):
        self.daily_cap = daily_cap
        self.cooldown = cooldown
        self.now = now or time.monotonic
        self.today = today or (lambda: datetime.now(timezone.utc).strftime("%Y-%m-%d"))
        self._last: dict[tuple[int, int], float] = {}
        self._count: dict[int, tuple[str, int]] = {}

    def check(self, guild_id: int, user_id: int) -> str | None:
        """None if allowed, else a short reason."""
        last = self._last.get((guild_id, user_id))
        now = self.now()
        if last is not None and now - last < self.cooldown:
            wait = math.ceil(self.cooldown - (now - last))
            return f"Slow down, try again in {wait}s."
        date, count = self._count.get(guild_id, ("", 0))
        if date == self.today() and count >= self.daily_cap:
            return "Today's /crush budget for this server is used up. Try tomorrow."
        return None

    def record(self, guild_id: int, user_id: int) -> None:
        self._last[(guild_id, user_id)] = self.now()
        today = self.today()
        date, count = self._count.get(guild_id, ("", 0))
        self._count[guild_id] = (today, count + 1 if today == date else 1)


class CrushState(OptOutSettings):
    """Legacy true flags mean an enabled server. False preserves a prior notice."""

    def _load_settings(self, stored: dict) -> None:
        notices = stored.get("notice")
        self.data["notice"] = {}
        if isinstance(notices, dict):
            self.data["notice"] = {guild: flag for guild, flag in notices.items() if isinstance(flag, bool)}

    def notice_posted(self, guild_id: int) -> bool:
        return self.data["notice"].get(str(guild_id)) is True

    def needs_notice(self, guild_id: int) -> bool:
        return str(guild_id) not in self.data["notice"]

    def mark_notice_posted(self, guild_id: int, enabled: bool = True) -> bool:
        self.data["notice"][str(guild_id)] = enabled
        return self._save()
