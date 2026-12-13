"""Natural-language intents for "bell ..." messages.

Turns everyday phrasing into a non-admin command plus a hint about *whose*
avatar / crush / info is meant, e.g.

    "bell show her pfp"        -> avatar,  target=reply   (the replied-to person)
    "bell show riya's photo"   -> avatar,  target=name:riya
    "bell who is my crush"     -> crush,   target=self
    "bell crush @aman"         -> crush,   target=mention
    "bell motivate me"         -> motivate, target=self
    "bell i'm a girl"          -> setgender, arg=female

Pure logic, no Discord imports, so it is unit-tested offline. Moderation
commands (kick, ban, warn, ...) are never produced here; the bot also blocks
them from the natural-language router.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

import crush_guess

SELF_WORDS = {"me", "my", "mine", "myself", "i"}
OTHER_PRONOUNS = {"her", "his", "him", "their", "them", "this", "that", "she", "he", "they", "theirs", "hers"}

AVATAR_WORDS = r"(?:avatar|avtar|pfp|dp|profile\s*pic(?:ture)?|profile\s*photo|display\s*pic(?:ture)?|photo|pic|picture|icon)s?"
AVATAR_RE = re.compile(r"\b" + AVATAR_WORDS + r"\b")
POSSESSIVE_AVATAR_RE = re.compile(r"'s\s+" + AVATAR_WORDS + r"\b|\b" + AVATAR_WORDS + r"\s+of\b")
BOT_WORDS = {"your", "ur", "yours", "bell", "bells", "bot"}
SHOW_RE = re.compile(
    r"\b(show|send|give|post|get|display|drop|share|pull up|lemme see|let me see)\b"
)
CRUSH_RE = re.compile(
    r"\bcrush\b|\bwho\s+(?:does|do|did)\s+.+?\s+(?:like|love|simp for|have feelings for)\b"
)
USERINFO_RE = re.compile(r"\b(user\s*info|whois|who\s+is|who's|info\s+(?:on|about|of)|details\s+(?:on|about|of))\b")
MOTIVATE_RE = re.compile(
    r"\b(motivat\w*|pep\s*talk|inspire|encourage|cheer\s+(?:me|him|her|them|us)\s+up|hype\s+(?:me|him|her|them)\s+up)\b"
)
SERVERINFO_RE = re.compile(r"\bserver\s*info\b|\babout\s+(?:this|the)\s+server\b")
MENTION_RE = re.compile(r"<@!?(\d+)>")

# Words removed before looking for a member's name in what is left.
FILLER = {
    "pls", "please", "plz", "can", "could", "would", "you", "u", "the", "a", "an",
    "of", "for", "to", "is", "s", "show", "send", "give", "post", "get", "see", "display", "drop", "share",
    "lemme", "let", "what", "whats", "how", "does", "do", "did", "look", "looks", "like", "who", "whos",
    "whois", "info", "on", "about", "details", "user", "userinfo", "find", "tell", "guess", "check", "and",
    "avatar", "avtar", "pfp", "dp", "profile", "pic", "picture", "photo", "display", "icon", "crush",
    "crushes", "love", "simp", "feelings", "have", "has", "this", "that", "now", "real", "current",
    "motivate", "motivation", "motivational", "inspire", "encourage", "cheer", "up", "hype", "pep",
    "talk", "quote", "some", "need", "want", "bro", "yaar", "yr", "na", "hai", "ka", "ki", "ke",
}


@dataclass(frozen=True)
class Intent:
    name: str  # avatar | crush | userinfo | motivate | setgender | serverinfo
    target: str = "none"  # self | bot | reply | mention | name:<text> | none
    arg: str = ""


def _clean(text: str) -> str:
    text = (text or "").strip().lower()
    text = text.replace("’", "'")
    return re.sub(r"\s+", " ", text)


def target_hint(text: str) -> str:
    """Whose the request is about: a mention, me/my, a pronoun (the replied-to person) or a name."""
    raw = text or ""
    if MENTION_RE.search(raw):
        return "mention"
    lowered = _clean(MENTION_RE.sub(" ", raw))
    # "show me her pfp": the "me" is who to show it to, not whose it is.
    lowered = re.sub(r"\b(show|send|give|get|tell|pull up|find)\s+me\b", r"\1", lowered)
    lowered = re.sub(r"\blet\s+me\s+see\b", "see", lowered)
    words = re.findall(r"[a-z0-9_.']+", lowered)
    bare = [w[:-2] if w.endswith("'s") else w for w in words]
    if any(w in SELF_WORDS for w in bare) and not any(w in ("your", "ur", "yours") for w in bare):
        return "self"
    if any(w in BOT_WORDS for w in bare):
        return "bot"
    leftovers = [w for w in bare if w and w not in FILLER and w not in OTHER_PRONOUNS and w not in SELF_WORDS]
    if leftovers:
        return "name:" + " ".join(leftovers[:3])
    if any(w in OTHER_PRONOUNS for w in bare):
        return "reply"
    return "none"


def parse(text: str) -> Intent | None:
    """The intent of a message addressed to Bell (with "bell" already stripped), or None."""
    lowered = _clean(text)
    if not lowered:
        return None
    gender = crush_guess.parse_self_gender(lowered)
    if gender and len(lowered.split()) <= 6:
        return Intent("setgender", "self", gender)
    if SERVERINFO_RE.search(lowered):
        return Intent("serverinfo")
    if CRUSH_RE.search(lowered) and len(lowered.split()) <= 10:
        hint = target_hint(text)
        return Intent("crush", "self" if hint == "none" else hint)
    if AVATAR_RE.search(lowered) and len(lowered.split()) <= 10:
        hint = target_hint(text)
        possessive = POSSESSIVE_AVATAR_RE.search(lowered)
        short_ask = len(lowered.split()) <= 3 and not re.search(r"\b(i|this|that|nice|love|cute|good)\b", lowered)
        if SHOW_RE.search(lowered) or possessive or short_ask:
            return Intent("avatar", "self" if hint == "none" else hint)
    if MOTIVATE_RE.search(lowered) and len(lowered.split()) <= 12:
        hint = target_hint(text)
        return Intent("motivate", "self" if hint in ("none", "self") else hint)
    if USERINFO_RE.search(lowered) and len(lowered.split()) <= 6:
        hint = target_hint(text)
        if hint not in ("none", "bot"):  # "who is the best player" stays a chat question unless a member matches
            return Intent("userinfo", hint)
    return None


def match_member_name(query: str, members: list[tuple[int, list[str]]]) -> int | None:
    """Find a member id by name: exact first, then a name starting with the query.

    ``members`` is [(id, [display name, username, global name, ...])]. Returns None
    when nothing matches or the prefix match is ambiguous.
    """
    query = _clean(query).lstrip("@")
    if len(query) < 2:
        return None
    exact, prefix = [], []
    for member_id, names in members:
        lowered = [_clean(n) for n in names if n]
        if query in lowered:
            exact.append(member_id)
        elif any(n.startswith(query) for n in lowered) or any(
            w.startswith(query) for n in lowered for w in n.split()
        ):
            prefix.append(member_id)
    if len(exact) == 1:
        return exact[0]
    if not exact and len(prefix) == 1:
        return prefix[0]
    return None


# Offline pep talks, used when the AI is unavailable or over budget.
MOTIVATION_LINES = (
    "Small steps still move you forward. Do one tiny thing now; momentum handles the rest.",
    "You don't have to feel ready. You just have to start. Ready shows up halfway through.",
    "The version of you a year from now is cheering for what you do today. Make them proud.",
    "Bad day? That's a chapter, not the whole book. Turn the page tomorrow.",
    "Discipline beats motivation. Motivation is the spark; showing up is the fire.",
    "You've survived 100% of your worst days so far. That's an undefeated record.",
    "Progress, not perfection. Done and a bit messy beats perfect and never started.",
    "Comparison steals your joy. Your only competition is who you were yesterday.",
    "Drink some water, fix your posture, and go get it. Bell believes in you.",
    "Every expert was once a beginner who refused to quit. Keep going.",
    "Your effort counts even when nobody claps. Bell is clapping anyway.",
    "Hard things are hard because they are worth it. You've got this.",
)

MOTIVATION_PROMPT = (
    "You are Bell, a warm, upbeat Discord friend. Write one short, genuine pep "
    "talk (2-4 sentences, at most 70 words) for {name}. {focus}Be specific and "
    "energetic, a little playful, no hashtags, no quotes from famous people, "
    "no medical or financial advice. If they sound like they are in crisis, "
    "be gentle and tell them to reach out to someone they trust or a local helpline."
)


def motivation_fallback(seed: int) -> str:
    return MOTIVATION_LINES[seed % len(MOTIVATION_LINES)]


def motivation_focus(text: str) -> str:
    """What the pep talk should be about, from "bell motivate me for my exam"."""
    match = re.search(r"\b(?:for|about|with|before|to)\s+(.{3,120})$", _clean(text))
    return match.group(1).strip(" .!?") if match else ""
