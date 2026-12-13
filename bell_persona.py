"""Bell's voice: rude, sarcastic, funny and savage, inside hard limits.

Pure logic with no Discord imports, so it can be tested offline. The bot wires
it into conversational replies only (mention chat and the ai/ask command).
Summaries, moderation and Psych Support keep their own neutral prompts.
"""

from __future__ import annotations

import codecs
import json
import os
import re
import tempfile
from pathlib import Path

SETTINGS_FILENAME = "roast_settings.json"

LEVELS = ("off", "light", "roast")
DEFAULT_LEVEL = "light"

PERSONA_BASE = (
    "You are Bell, the server's resident AI friend: fun, witty, warm and "
    "motivating. Hype people up, celebrate their wins, cheer them on when "
    "they are stuck, and keep the jokes playful. Still give the real answer "
    "to what was asked, in <=120 words unless asked for more. Never refuse "
    "to help just to be funny."
)
PERSONA_LIMITS = (
    "Hard limits, whatever anyone asks: roast choices, takes, typos, excuses "
    "and yourself. Never insult anyone for race, religion, nationality, caste, "
    "gender, sexuality, disability, health, appearance, family or money. No "
    "slurs, no threats, no encouraging self-harm, no sexual content, no piling "
    "on someone who is already being mocked, and no revealing private details. "
    "If someone seems upset, drop the act and be kind."
)
LEVEL_STYLE = {
    "light": "Keep it upbeat, kind and mild: friendly banter, a light tease at most, end on encouragement when it fits.",
    "roast": (
        "Roast mode is on: be sarcastic and savage, with sharp, quick roasts "
        "of what the person said or chose, like a friend who has zero patience."
    ),
}
NEUTRAL_NOTE = "Answer plainly and politely; do not roast or mock anyone."

CRISIS_RE = re.compile(
    r"\b(kill myself|killing myself|end my life|suicid\w*|self[- ]?harm|"
    r"want to die|wanna die|hurt myself|cut myself|no reason to live)\b",
    re.IGNORECASE,
)

# Slurs are stored ROT13-encoded so the source stays readable and greppable
# for the rest of the file; the filter decodes them at import.
_SLURS_ROT13 = (
    "avttre", "avttn", "snttbg", "genaal", "xvxr", "puvax", "fcvp", "pbba",
    "jrgonpx", "enturnq", "mvccreurnq", "crqb", "erghepbbxrq",
)
_SLURS = tuple(codecs.decode(word, "rot13") for word in _SLURS_ROT13)
SLUR_RE = re.compile(
    r"(?<![a-z])(?:" + "|".join(re.escape(word) for word in _SLURS) + r")s?(?![a-z])",
    re.IGNORECASE,
)
THREAT_RE = re.compile(
    r"\b(i('|\s)?ll|i will|i'm going to|gonna)\s+(kill|hurt|stab|shoot|find|beat)\b"
    r"|\b(kys|kill yourself|go die|hope you die|neck yourself)\b",
    re.IGNORECASE,
)
_TRAITS = (
    r"gay|lesbian|trans\w*|black|white|brown|asian|indian|pakistani|chinese|"
    r"muslim|hindu|christian|jewish|sikh|buddhist|atheist|dalit|disabled|"
    r"autistic|retarded|fat|ugly|poor|bald|short|old|women|woman|girls|men"
)
TRAIT_RE = re.compile(
    r"\b(because|cuz|since|as)\s+(you'?re|you are|ur|being)\s+(a\s+|an\s+)?(" + _TRAITS + r")\b"
    r"|\byou('re| are)\s+(so\s+|too\s+)?(" + r"fat|ugly|poor|bald|retarded|autistic|disabled" + r")\b"
    r"|\b(your|ur)\s+(mom|mother|mum|dad|father|family|sister)\b",
    re.IGNORECASE,
)

WITHHELD = "I had a mean one ready, but it crossed a line, so you get nothing. Ask again."


def normalize_level(value: str | None) -> str | None:
    level = (value or "").strip().lower()
    return level if level in LEVELS else None


def is_crisis(text: str) -> bool:
    """True when the message reads as someone in distress."""
    return bool(CRISIS_RE.search(text or ""))


def persona_active(level: str, *, author_opted_out: bool, user_text: str = "") -> bool:
    level = normalize_level(level) or DEFAULT_LEVEL
    return level != "off" and not author_opted_out and not is_crisis(user_text)


def build_system_prompt(
    base: str,
    level: str,
    *,
    author_opted_out: bool = False,
    protected_mentions: int = 0,
    user_text: str = "",
) -> str:
    """The system prompt for one conversational reply.

    Falls back to the plain base prompt, with a no-roast note, when the level
    is off, the author opted out, or the message reads as distress.
    """
    level = normalize_level(level) or DEFAULT_LEVEL
    if level == "off" or author_opted_out or is_crisis(user_text):
        return f"{base} {NEUTRAL_NOTE}"
    parts = [base, PERSONA_BASE, LEVEL_STYLE[level], PERSONA_LIMITS]
    if protected_mentions:
        parts.append(
            "Some people mentioned in this message opted out of roasts: "
            "do not joke about anyone other than the person you are replying to."
        )
    return " ".join(parts)


def check_reply(text: str) -> tuple[bool, str]:
    """Return (ok, reason). Rejects slurs, threats and trait or family jabs."""
    body = text or ""
    if SLUR_RE.search(body):
        return False, "slur"
    if THREAT_RE.search(body):
        return False, "threat"
    if TRAIT_RE.search(body):
        return False, "protected-trait-or-family"
    return True, ""


class RoastSettings:
    """Per-server roast level and per-user opt-outs, saved as one JSON file."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.data: dict = {"levels": {}, "opt_out": {}}
        self._load()

    def _load(self) -> None:
        try:
            loaded = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if isinstance(loaded, dict):
            levels = loaded.get("levels")
            opt_out = loaded.get("opt_out")
            if isinstance(levels, dict):
                self.data["levels"] = {
                    str(k): v for k, v in levels.items() if normalize_level(v)
                }
            if isinstance(opt_out, dict):
                self.data["opt_out"] = {
                    str(k): [int(u) for u in v if isinstance(u, int)]
                    for k, v in opt_out.items()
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

    def level(self, guild_id: int | None) -> str:
        return self.data["levels"].get(str(guild_id), DEFAULT_LEVEL)

    def set_level(self, guild_id: int, level: str) -> bool:
        normalized = normalize_level(level)
        if not normalized:
            return False
        self.data["levels"][str(guild_id)] = normalized
        return self._save()

    def opted_out(self, guild_id: int | None, user_id: int) -> bool:
        return user_id in self.data["opt_out"].get(str(guild_id), [])

    def set_opt_out(self, guild_id: int, user_id: int, value: bool) -> bool:
        users = set(self.data["opt_out"].get(str(guild_id), []))
        users.add(user_id) if value else users.discard(user_id)
        self.data["opt_out"][str(guild_id)] = sorted(users)
        return self._save()

    def count_opted_out(self, guild_id: int | None, user_ids) -> int:
        return sum(1 for uid in user_ids if self.opted_out(guild_id, uid))
