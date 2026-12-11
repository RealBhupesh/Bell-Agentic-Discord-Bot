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
import os
import re
import tempfile
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

# Groq free tier for openai/gpt-oss-120b: 30 req/min, 1K req/day, 8K tok/min,
# 200K tok/day. One request must stay well under the per-minute token limit,
# reasoning tokens included.
STATE_FILENAME = "crush_guess_state.json"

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
MENTION_RE = re.compile(r"<@!?(\d+)>")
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
    text = PHONE_RE.sub("", text)
    return re.sub(r"\s+", " ", text).strip()


def usable(msg: Msg, excluded: set[int]) -> bool:
    return not msg.is_bot and msg.author_id not in excluded


def count_interactions(msgs: list[Msg], target_id: int, excluded: set[int]) -> Counter:
    """Who the target talks to most: replies, mentions and adjacent turns.

    Bots and excluded (opted-out) members are never counted.
    """
    counts: Counter = Counter()
    bot_ids = {m.author_id for m in msgs if m.is_bot}

    def add(other: int | None, weight: int) -> None:
        if other is None or other == target_id or other in excluded or other in bot_ids:
            return
        counts[other] += weight

    by_channel: dict[int, list[Msg]] = {}
    for msg in msgs:
        if not msg.is_bot:
            by_channel.setdefault(msg.channel_id, []).append(msg)
    for channel_msgs in by_channel.values():
        channel_msgs.sort(key=lambda m: m.created_at)
        for index, msg in enumerate(channel_msgs):
            if msg.author_id == target_id:
                add(msg.reply_to_author_id, 3)
                for mentioned in msg.mention_ids:
                    add(mentioned, 1)
            elif target_id in msg.mention_ids or msg.reply_to_author_id == target_id:
                add(msg.author_id, 3 if msg.reply_to_author_id == target_id else 1)
            # Adjacent turns: the target's message and a neighbour by someone else.
            for step in (-1, 1):
                j = index + step
                if 0 <= j < len(channel_msgs):
                    other = channel_msgs[j]
                    close = abs(other.created_at - msg.created_at) <= ADJACENT_SECONDS
                    if close and msg.author_id == target_id and other.author_id != target_id:
                        add(other.author_id, 1)
    return counts


def pseudonyms(ranked_ids: list[int]) -> dict[int, str]:
    """Member A, B, ... in rank order. The target is "Target"."""
    letters = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    result: dict[int, str] = {}
    for position, uid in enumerate(ranked_ids):
        suffix = letters[position] if position < len(letters) else str(position + 1)
        result[uid] = f"Member {suffix}"
    return result


def build_history_file(
    msgs: list[Msg],
    target_id: int,
    excluded: set[int],
    counts: Counter,
    char_budget: int,
) -> tuple[str, dict[int, str], int]:
    """One in-memory text file, newest context first, trimmed to the budget.

    Returns (text, pseudonym map, lines kept). Prefers the target's own
    messages plus the messages around them from people they interact with.
    """
    ranked = [uid for uid, _ in counts.most_common()]
    names = pseudonyms(ranked)
    names[target_id] = "Target"
    ordered = sorted((m for m in msgs if usable(m, excluded)), key=lambda m: m.created_at)
    relevant = {m.id for m in ordered if m.author_id == target_id}
    for index, msg in enumerate(ordered):
        if msg.author_id != target_id:
            continue
        for step in (-1, 1):
            j = index + step
            if 0 <= j < len(ordered):
                other = ordered[j]
                if (
                    other.author_id != target_id
                    and other.author_id in names
                    and abs(other.created_at - msg.created_at) <= ADJACENT_SECONDS
                ):
                    relevant.add(other.id)
    lines: list[tuple[float, str]] = []
    for msg in ordered:
        if msg.id not in relevant or msg.author_id not in names:
            continue
        text = clean_text(msg.content, names)
        if len(text) < 2:
            continue
        lines.append((msg.created_at, f"{names[msg.author_id]}: {text[:300]}"))
    kept: list[str] = []
    used = 0
    for _, line in reversed(lines):  # newest first, until the budget is spent
        if used + len(line) + 1 > char_budget:
            break
        kept.append(line)
        used += len(line) + 1
    kept.reverse()
    return "\n".join(kept), names, len(kept)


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
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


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
    chemistry = re.sub(r"\s+", " ", str(model_json.get("chemistry") or "")).strip()
    if chemistry:
        out.append(f"Chemistry read: {chemistry[:500]}")
    tags = model_json.get("vibe_tags")
    if isinstance(tags, list) and tags:
        out.append("Vibe: " + ", ".join(str(t)[:24] for t in tags[:4]))
    guess_label = str(model_json.get("guess") or "").strip()
    try:
        confidence = float(model_json.get("confidence"))
    except (TypeError, ValueError):
        confidence = 0.0
    guess_uid = next((uid for uid in top if names.get(uid, "").lower() == guess_label.lower()), None)
    if guess_uid is not None and confidence >= CONFIDENCE_FLOOR:
        partner_gender = gender_of(guess_uid)
        if target_gender and partner_gender:
            gender_line = "opposite gender (by server roles)" if target_gender != partner_gender else "same gender (by server roles)"
        else:
            gender_line = UNKNOWN_GENDER
        out.append(
            f"Likely crush (a guess, {int(confidence * 100)}% sure): "
            f"**{display.get(guess_uid, 'someone')}**. {gender_line}."
        )
    else:
        out.append("Likely crush: no clear guess.")
    out.append(f"\n_{DISCLAIMER}_")
    return "\n".join(out)


FEMALE_ROLE_WORDS = {"female", "girl", "girls", "woman", "women", "she", "her", "lady", "ladies", "queen"}
MALE_ROLE_WORDS = {"male", "boy", "boys", "man", "men", "he", "him", "guy", "guys", "king"}


def gender_from_role_names(role_names: list[str]) -> str | None:
    """Gender only from the server's own role names (never from chat text).

    Returns None when no role says so, or when roles disagree.
    """
    female = male = False
    for name in role_names:
        words = set(re.findall(r"[a-z]+", (name or "").lower()))
        if "\u2640" in (name or "") or words & FEMALE_ROLE_WORDS:
            female = True
        if "\u2642" in (name or "") or words & MALE_ROLE_WORDS:
            male = True
    if female == male:
        return None
    return "female" if female else "male"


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
        self.now = now or __import__("time").monotonic
        self.today = today or (lambda: datetime.now(timezone.utc).strftime("%Y-%m-%d"))
        self._last: dict[tuple[int, int], float] = {}
        self._count: dict[tuple[int, str], int] = {}

    def check(self, guild_id: int, user_id: int) -> str | None:
        """None if allowed, else a short reason."""
        last = self._last.get((guild_id, user_id))
        if last is not None and self.now() - last < self.cooldown:
            wait = int(self.cooldown - (self.now() - last)) + 1
            return f"Slow down, try again in {wait}s."
        if self._count.get((guild_id, self.today()), 0) >= self.daily_cap:
            return "Today's /crush budget for this server is used up. Try tomorrow."
        return None

    def record(self, guild_id: int, user_id: int) -> None:
        self._last[(guild_id, user_id)] = self.now()
        key = (guild_id, self.today())
        self._count[key] = self._count.get(key, 0) + 1
        for stale in [k for k in self._count if k[1] != self.today()]:
            del self._count[stale]


@dataclass
class CrushState:
    """Opt-outs and the once-only notice flag. No chat content is ever stored."""

    path: Path
    data: dict = field(default_factory=lambda: {"opt_out": {}, "notice": {}})

    def __post_init__(self) -> None:
        self.path = Path(self.path)
        try:
            loaded = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if isinstance(loaded, dict):
            opt = loaded.get("opt_out")
            notice = loaded.get("notice")
            if isinstance(opt, dict):
                self.data["opt_out"] = {
                    str(k): sorted({int(u) for u in v if isinstance(u, int)})
                    for k, v in opt.items()
                    if isinstance(v, list)
                }
            if isinstance(notice, dict):
                self.data["notice"] = {str(k): True for k, v in notice.items() if v is True}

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

    def opted_out(self, guild_id: int, user_id: int) -> bool:
        return user_id in self.data["opt_out"].get(str(guild_id), [])

    def opted_out_set(self, guild_id: int) -> set[int]:
        return set(self.data["opt_out"].get(str(guild_id), []))

    def set_opt_out(self, guild_id: int, user_id: int, value: bool) -> bool:
        users = self.opted_out_set(guild_id)
        users.add(user_id) if value else users.discard(user_id)
        self.data["opt_out"][str(guild_id)] = sorted(users)
        return self._save()

    def notice_posted(self, guild_id: int) -> bool:
        return self.data["notice"].get(str(guild_id)) is True

    def mark_notice_posted(self, guild_id: int) -> bool:
        self.data["notice"][str(guild_id)] = True
        return self._save()
