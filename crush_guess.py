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
QUICK_REPLY_SECONDS = 90
RECENCY_HALF_LIFE_DAYS = 14.0
RESULT_CACHE_SECONDS = 1800
METER_WIDTH = 10

NOTICE = (
    "\U0001f498 **Heads up: Bell's crush finder is on in this server.** `bell crush @member` "
    "(or `/crush`) reads that member's recent chats with an AI model, scores who they vibe "
    "with most (opposite gender, from `/setgender` or gender roles) and makes a playful guess. "
    "Chats are never stored, and it's a guess from chat patterns, not a fact. "
    "Don't want to be part of it? `/nocrush` and Bell skips you completely (`/crushme` undoes it)."
)
DISCLAIMER = (
    "Just a playful guess from chat patterns, not anyone's real feelings. "
    "`/nocrush` opts you out."
)
UNKNOWN_GENDER = "gender not set for one of them (use `/setgender`)"
OPPOSITE_GENDER = "opposite gender \u2714"

SYSTEM_PROMPT = (
    "You write a short, playful read-out about how one Discord member (the Target) "
    "chats with the people around them, for a friends' server. You are given a "
    "chat excerpt with pseudonyms and locally computed bond stats: who the Target "
    "reaches out to, who reaches back, quick replies and back-and-forth turns. "
    "Weigh mutual, recent, quick back-and-forth above sheer volume. "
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

    for channel_msgs in _by_channel(m for m in msgs if not m.is_bot).values():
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


def _by_channel(msgs) -> dict[int, list[Msg]]:
    """Group messages per channel, each list sorted oldest first."""
    grouped: dict[int, list[Msg]] = {}
    for msg in msgs:
        grouped.setdefault(msg.channel_id, []).append(msg)
    for channel_msgs in grouped.values():
        channel_msgs.sort(key=lambda m: m.created_at)
    return grouped


@dataclass
class Bond:
    """How the target and one other member interact, from the scanned history."""

    outgoing: float = 0.0  # target replies to / mentions them
    incoming: float = 0.0  # they reply to / mention the target
    turns: float = 0.0  # back-and-forth: consecutive messages between the two
    quick_replies: int = 0  # either one answering the other within QUICK_REPLY_SECONDS
    last_seen: float = 0.0

    @property
    def mutual(self) -> float:
        """0 (one-sided) to 1 (perfectly two-way)."""
        high = max(self.outgoing, self.incoming)
        return min(self.outgoing, self.incoming) / high if high else 0.0

    @property
    def score(self) -> float:
        # Two-way bonds rank above one-sided ones: x0.75 one-sided, x1.25 fully mutual.
        base = self.outgoing + self.incoming + self.turns + 0.5 * self.quick_replies
        return base * (0.75 + 0.5 * self.mutual)

    def direction(self) -> str:
        """One of "mutual", "outgoing" (the target reaches out more), "incoming" or "nearby"."""
        if self.outgoing == 0 and self.incoming == 0:
            return "nearby"
        if self.mutual >= 0.5:
            return "mutual"
        return "outgoing" if self.outgoing > self.incoming else "incoming"


def direction_label(direction: str, target_name: str) -> str:
    return {
        "mutual": "mutual",
        "outgoing": f"{target_name} reaches out more",
        "incoming": f"they reach out to {target_name} more",
        "nearby": "chats nearby",
    }.get(direction, "")


def unmask(text: str, names: dict[int, str], display: dict[int, str], target_name: str) -> str:
    """Swap the model's pseudonyms ("Member A", "Target") back to display names."""
    real = {label: display.get(uid, "someone") for uid, label in names.items() if label != "Target"}
    real["Target"] = target_name
    if not text:
        return text
    pattern = re.compile(
        r"\b(" + "|".join(re.escape(label) for label in sorted(real, key=len, reverse=True)) + r")\b"
    )
    return pattern.sub(lambda match: real[match.group(1)], text)


def recency_weight(created_at: float, now: float, half_life_days: float = RECENCY_HALF_LIFE_DAYS) -> float:
    """1.0 for a message sent now, 0.5 after one half-life, never below 0.05."""
    age_days = max(0.0, now - created_at) / 86400.0
    return max(0.05, 0.5 ** (age_days / half_life_days))


def analyze_bonds(
    msgs: list[Msg], target_id: int, excluded: set[int], now: float | None = None
) -> dict[int, Bond]:
    """Directional, recency-weighted bonds between the target and everyone else.

    Replies weigh 3, mentions 1, a back-and-forth turn 1, each scaled by how
    recent it is. Bots and excluded (opted-out) members are never counted.
    """
    usable_msgs = [m for m in msgs if usable(m, excluded)]
    bot_ids = {m.author_id for m in msgs if m.is_bot}
    if now is None:
        now = max((m.created_at for m in usable_msgs), default=0.0)
    bonds: dict[int, Bond] = {}

    def bond(other: int | None) -> Bond | None:
        if other is None or other == target_id or other in excluded or other in bot_ids:
            return None
        return bonds.setdefault(other, Bond())

    for channel_msgs in _by_channel(usable_msgs).values():
        for index, msg in enumerate(channel_msgs):
            w = recency_weight(msg.created_at, now)
            prev = channel_msgs[index - 1] if index else None
            if msg.author_id == target_id:
                b = bond(msg.reply_to_author_id)
                if b is not None:
                    b.outgoing += 3 * w
                    b.last_seen = max(b.last_seen, msg.created_at)
                for mentioned in msg.mention_ids:
                    b = bond(mentioned)
                    if b is not None:
                        b.outgoing += w
                        b.last_seen = max(b.last_seen, msg.created_at)
            else:
                b = bond(msg.author_id)
                if b is not None and (msg.reply_to_author_id == target_id or target_id in msg.mention_ids):
                    b.incoming += (3 if msg.reply_to_author_id == target_id else 1) * w
                    b.last_seen = max(b.last_seen, msg.created_at)
            # A turn: this message directly follows one by the other person, soon after.
            if prev is None or prev.author_id == msg.author_id:
                continue
            gap = msg.created_at - prev.created_at
            if gap > ADJACENT_SECONDS or target_id not in (prev.author_id, msg.author_id):
                continue
            other_id = prev.author_id if msg.author_id == target_id else msg.author_id
            b = bond(other_id)
            if b is None:
                continue
            b.turns += w
            b.last_seen = max(b.last_seen, msg.created_at)
            if gap <= QUICK_REPLY_SECONDS:
                b.quick_replies += 1
    return {uid: b for uid, b in bonds.items() if b.score > 0}


def rank_bonds(bonds: dict[int, Bond]) -> Counter:
    """Bond scores as a Counter (rounded, at least 1) so callers can use most_common()."""
    return Counter({uid: max(1, round(b.score)) for uid, b in bonds.items()})


def meter(fraction: float, width: int = METER_WIDTH) -> str:
    filled = max(0, min(width, round(fraction * width)))
    return "\u2588" * filled + "\u2591" * (width - filled)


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
    # Neighbours are looked up per channel: a message in another channel posted
    # at the same moment is not part of the target's conversation.
    for channel_msgs in _by_channel(ordered).values():
        for index, msg in enumerate(channel_msgs):
            if msg.author_id != target_id:
                continue
            for step in (-1, 1):
                j = index + step
                if 0 <= j < len(channel_msgs):
                    other = channel_msgs[j]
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
    overhead = len(SYSTEM_PROMPT) + 1300  # counts and bond-stats blocks, wrapper text
    return max(2000, INPUT_TOKEN_BUDGET * CHARS_PER_TOKEN - overhead)


def counts_block(counts: Counter, names: dict[int, str], limit: int = MAX_PARTNERS_SHOWN) -> str:
    top = counts.most_common(limit)
    if not top:
        return "Interaction counts: none found."
    return "Interaction counts (computed locally): " + ", ".join(
        f"{names[uid]} {score}" for uid, score in top if uid in names
    )


def bonds_block(bonds: dict[int, Bond], names: dict[int, str], limit: int = MAX_PARTNERS_SHOWN) -> str:
    ranked = sorted(bonds.items(), key=lambda item: item[1].score, reverse=True)[:limit]
    if not ranked:
        return ""
    rows = [
        f"- {names[uid]}: target reaches out {b.outgoing:.1f}, reaches back {b.incoming:.1f}, "
        f"back-and-forth {b.turns:.1f}, quick replies {b.quick_replies}, "
        f"{direction_label(b.direction(), 'Target')}"
        for uid, b in ranked
        if uid in names
    ]
    return "Bond stats (computed locally, recent weighs more):\n" + "\n".join(rows)


def build_messages(
    history_text: str,
    counts: Counter,
    names: dict[int, str],
    bonds: dict[int, Bond] | None = None,
) -> list[dict[str, str]]:
    stats = bonds_block(bonds or {}, names)
    user = (
        f"{counts_block(counts, names)}\n{stats}\n\nChat excerpt (oldest to newest):\n"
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


def parse_confidence(value) -> float:
    """0..1 from a model value that may be 0.8, "0.8", 80 or "80%"."""
    try:
        number = float(str(value).strip().rstrip("%"))
    except (TypeError, ValueError):
        return 0.0
    if number > 1.0:
        number /= 100.0
    return max(0.0, min(1.0, number))


@dataclass
class CrushResult:
    """Everything the reply shows, as plain data (the bot turns it into an embed)."""

    target_name: str
    lines_used: int
    partners: list[tuple[str, int, float, str]]  # (display name, crush score 0-100, meter fraction, direction)
    chemistry: str = ""
    vibe_tags: list[str] = field(default_factory=list)
    guess_name: str | None = None
    confidence: float = 0.0
    gender_line: str = ""
    crush_score: int = 0
    guess_source: str = ""  # "ai" (the model's pick) or "chats" (top local score)
    note: str = ""

    def text(self) -> str:
        """Plain-text version (fallback when embeds can't be sent)."""
        out = [f"**Crush guess for {self.target_name}** (from {self.lines_used} chat lines)"]
        if not self.partners:
            out.append("Nothing to go on: no clear conversations with anyone in the history I can read.")
            out.append(f"\n_{DISCLAIMER}_")
            return "\n".join(out)
        out.append("Vibes most with: " + ", ".join(f"{name} ({score}%)" for name, score, _, _ in self.partners))
        if self.chemistry:
            out.append(f"Chemistry read: {self.chemistry}")
        if self.vibe_tags:
            out.append("Vibe: " + ", ".join(self.vibe_tags))
        if self.guess_name:
            out.append(
                f"Crush: **{self.guess_name}**, crush score {self.crush_score}/100. {self.gender_line}."
            )
        else:
            out.append("Crush: no clear guess.")
        if self.note:
            out.append(self.note)
        out.append(f"\n_{DISCLAIMER}_")
        return "\n".join(out)


def crush_score(strength: float, mutual: float, confidence: float = 0.0) -> int:
    """0-100: how strong the bond is vs the top one, how two-way it is, and the AI's confidence."""
    raw = 100 * (0.55 * strength + 0.30 * mutual + 0.15 * confidence)
    return int(max(1, min(99, round(raw))))


def apply_gender_preference(
    counts: Counter, target_gender: str | None, gender_of: Callable[[int], str | None]
) -> tuple[Counter, str]:
    """Drop partners known to be the same gender as the target.

    People with no gender set stay in. Returns (filtered counts, note for the reply).
    If that would leave nobody, everyone is kept and the note says so.
    """
    if not target_gender:
        return counts, ""
    kept = Counter({uid: n for uid, n in counts.items() if gender_of(uid) in (None, _opposite(target_gender))})
    if not kept and counts:
        return counts, "No opposite-gender match in the chats I read, so this ranks everyone."
    return kept, ""


def _opposite(gender: str) -> str:
    return "male" if gender == "female" else "female"


def build_result(
    *,
    target_name: str,
    counts: Counter,
    names: dict[int, str],
    display: dict[int, str],
    model_json: dict,
    target_gender: str | None,
    gender_of: Callable[[int], str | None],
    lines_used: int,
    bonds: dict[int, Bond] | None = None,
    note: str = "",
) -> CrushResult:
    """Always names the top candidate when there is one.

    The model may pick a different person, but only from the local top list
    (it can't invent anyone), and only when it is confident enough.
    """
    bonds = bonds or {}
    top = [uid for uid, _ in counts.most_common(MAX_PARTNERS_SHOWN)]
    best = max((counts[uid] for uid in top), default=1) or 1

    def mutual_of(uid: int) -> float:
        return bonds[uid].mutual if uid in bonds else 0.5

    partners = [
        (
            display.get(uid, "someone"),
            crush_score(counts[uid] / best, mutual_of(uid)),
            counts[uid] / best,
            direction_label(bonds[uid].direction(), target_name) if uid in bonds else "",
        )
        for uid in top
    ]
    result = CrushResult(target_name=target_name, lines_used=lines_used, partners=partners, note=note)
    if not top:
        return result
    chemistry = re.sub(r"\s+", " ", str(model_json.get("chemistry") or "")).strip()
    result.chemistry = unmask(chemistry, names, display, target_name)[:500]
    tags = model_json.get("vibe_tags")
    if isinstance(tags, list):
        result.vibe_tags = [
            unmask(str(t).strip(), names, display, target_name)[:24] for t in tags[:4] if str(t).strip()
        ]
    guess_label = str(model_json.get("guess") or "").strip()
    confidence = parse_confidence(model_json.get("confidence"))
    guess_uid = next((uid for uid in top if names.get(uid, "").lower() == guess_label.lower()), None)
    if guess_uid is not None and confidence >= CONFIDENCE_FLOOR:
        result.guess_source = "ai"
    else:
        guess_uid, confidence = top[0], (confidence if guess_uid == top[0] else 0.5)
        result.guess_source = "chats"
    partner_gender = gender_of(guess_uid)
    if target_gender and partner_gender and target_gender != partner_gender:
        gender_line = OPPOSITE_GENDER
    elif target_gender and partner_gender:
        gender_line = "same gender"
    else:
        gender_line = UNKNOWN_GENDER
    result.guess_name = display.get(guess_uid, "someone")
    result.confidence = confidence
    result.gender_line = gender_line
    result.crush_score = crush_score(counts[guess_uid] / best, mutual_of(guess_uid), confidence)
    return result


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
    bonds: dict[int, Bond] | None = None,
) -> str:
    """The playful reply as plain text. Only people from the local top list can be the guess."""
    return build_result(
        target_name=target_name, counts=counts, names=names, display=display,
        model_json=model_json, target_gender=target_gender, gender_of=gender_of,
        lines_used=lines_used, bonds=bonds,
    ).text()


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


SELF_GENDER_WORDS = {
    "female": "female", "girl": "female", "woman": "female", "lady": "female", "gal": "female",
    "male": "male", "boy": "male", "man": "male", "guy": "male", "dude": "male",
}
SELF_GENDER_RE = re.compile(
    r"\b(?:i\s*am|i'?m|im)\s+(?:a\s+)?(" + "|".join(SELF_GENDER_WORDS) + r")\b", re.IGNORECASE
)


def parse_gender_word(word: str) -> str | None:
    """'girl' -> 'female', 'Male' -> 'male', anything else None."""
    return SELF_GENDER_WORDS.get((word or "").strip().lower())


def parse_self_gender(text: str) -> str | None:
    """Gender a member states about themselves ("I'm a girl", "i am male"), else None."""
    match = SELF_GENDER_RE.search(text or "")
    return parse_gender_word(match.group(1)) if match else None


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

    def refund(self, guild_id: int) -> None:
        """Give back today's daily-cap slot (the run found nothing to analyze).

        The invoker's cooldown stays, so a refund can't be used to spam scans.
        """
        key = (guild_id, self.today())
        if self._count.get(key, 0) > 0:
            self._count[key] -= 1


class ResultCache:
    """Recent results per (guild, target), in memory only, so re-runs don't re-roll.

    Holds only the rendered result (names and the model's playful text), never chat history.
    """

    def __init__(self, ttl: float = RESULT_CACHE_SECONDS, now: Callable[[], float] | None = None):
        self.ttl = ttl
        self.now = now or __import__("time").monotonic
        self._items: dict[tuple[int, int], tuple[float, CrushResult]] = {}

    def get(self, guild_id: int, target_id: int) -> CrushResult | None:
        item = self._items.get((guild_id, target_id))
        if item is None:
            return None
        if self.now() - item[0] > self.ttl:
            del self._items[(guild_id, target_id)]
            return None
        return item[1]

    def put(self, guild_id: int, target_id: int, result: CrushResult) -> None:
        self._items[(guild_id, target_id)] = (self.now(), result)

    def clear_guild(self, guild_id: int) -> None:
        """Drop a server's cached results (e.g. someone opted out and may be named in one)."""
        for key in [k for k in self._items if k[0] == guild_id]:
            del self._items[key]


@dataclass
class CrushState:
    """Opt-outs, the once-only notice flag and on/off. No chat content is ever stored."""

    path: Path
    data: dict = field(default_factory=lambda: {"opt_out": {}, "notice": {}})
    # Gender members set for themselves: {"guild_id": {"user_id": "male"|"female"}}.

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
            genders = loaded.get("gender")
            if isinstance(genders, dict):
                cleaned = {
                    str(g): {str(u): v for u, v in users.items() if v in ("male", "female")}
                    for g, users in genders.items()
                    if isinstance(users, dict)
                }
                cleaned = {g: users for g, users in cleaned.items() if users}
                if cleaned:
                    self.data["gender"] = cleaned
            disabled = loaded.get("disabled")
            if isinstance(disabled, dict) and disabled:
                self.data["disabled"] = {str(k): True for k, v in disabled.items() if v is True}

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

    def enabled(self, guild_id: int) -> bool:
        """On by default in every server, until an admin turns it off."""
        return str(guild_id) not in self.data.get("disabled", {})

    def gender(self, guild_id: int, user_id: int) -> str | None:
        return self.data.get("gender", {}).get(str(guild_id), {}).get(str(user_id))

    def set_gender(self, guild_id: int, user_id: int, gender: str | None) -> bool:
        """Set ("male"/"female") or clear (None) a member's own gender."""
        genders = self.data.setdefault("gender", {})
        users = genders.setdefault(str(guild_id), {})
        if gender in ("male", "female"):
            users[str(user_id)] = gender
        else:
            users.pop(str(user_id), None)
        if not users:
            genders.pop(str(guild_id), None)
        if not genders:
            self.data.pop("gender", None)
        return self._save()

    def set_enabled(self, guild_id: int, value: bool) -> bool:
        """Turn crush on or off. Turning it back on never re-posts the notice."""
        disabled = self.data.setdefault("disabled", {})
        if value:
            disabled.pop(str(guild_id), None)
            if not disabled:
                self.data.pop("disabled", None)
        else:
            disabled[str(guild_id)] = True
        return self._save()
