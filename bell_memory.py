"""Bell remembers what people explicitly tell it. Nothing is scraped from chat.

A member runs /remember <fact about me>. Bell keeps a short list per person,
shows it with /whatdoyouknow and deletes it with /forgetme. Notes are only
ever used when that same person talks to Bell, never shown to anyone else.
"""

from __future__ import annotations

import re
from pathlib import Path

from bell_store import JsonStore

STATE_FILENAME = "bell_memory.json"
MAX_NOTES = 15
MAX_NOTE_CHARS = 160
MIN_NOTE_CHARS = 3

URL_RE = re.compile(r"https?://\S+|www\.\S+", re.IGNORECASE)
MENTION_RE = re.compile(r"<@[!&]?\d+>|@everyone|@here")
SECRET_RE = re.compile(
    r"(password|passcode|\bpin\b|otp|cvv|card number|api[ _-]?key|token|secret|"
    r"\b\d{9,}\b|[\w.+-]+@[\w-]+\.[\w.-]+)",
    re.IGNORECASE,
)


def sanitize(text: str) -> str:
    text = URL_RE.sub("", text or "")
    text = MENTION_RE.sub("", text)
    return re.sub(r"\s+", " ", text).strip()[:MAX_NOTE_CHARS]


class MemoryStore(JsonStore):
    def __init__(self, path: Path):
        super().__init__(path, {"notes": {}})

    @staticmethod
    def _key(guild_id: int, user_id: int) -> str:
        return f"{guild_id}:{user_id}"

    def notes(self, guild_id: int, user_id: int) -> list[str]:
        return list(self.data["notes"].get(self._key(guild_id, user_id), []))

    def add(self, guild_id: int, user_id: int, text: str) -> tuple[bool, str]:
        """Returns (ok, message for the user)."""
        note = sanitize(text)
        if len(note) < MIN_NOTE_CHARS:
            return False, "Tell me something to remember, like `/remember I support Mumbai Indians`."
        if SECRET_RE.search(note):
            return False, "That looks like a password, number or email. I don't keep those."
        notes = self.notes(guild_id, user_id)
        if any(n.lower() == note.lower() for n in notes):
            return True, "Already knew that."
        if len(notes) >= MAX_NOTES:
            return False, f"I'm holding {MAX_NOTES} notes about you already. `/forgetme` to wipe, or `/forget <number>`."
        notes.append(note)
        self.data["notes"][self._key(guild_id, user_id)] = notes
        saved = self.save()
        return True, "Noted." + ("" if saved else " (Saving failed, so I may forget after a restart.)")

    def forget_one(self, guild_id: int, user_id: int, number: int) -> bool:
        notes = self.notes(guild_id, user_id)
        if not 1 <= number <= len(notes):
            return False
        notes.pop(number - 1)
        key = self._key(guild_id, user_id)
        if notes:
            self.data["notes"][key] = notes
        else:
            self.data["notes"].pop(key, None)
        self.save()
        return True

    def forget_all(self, guild_id: int, user_id: int) -> int:
        removed = len(self.notes(guild_id, user_id))
        self.data["notes"].pop(self._key(guild_id, user_id), None)
        self.save()
        return removed

    def prompt_block(self, guild_id: int, user_id: int) -> str:
        """For the model, about the person who is talking to Bell right now."""
        notes = self.notes(guild_id, user_id)
        if not notes:
            return ""
        joined = "; ".join(notes)
        return (
            "Things this person told you to remember about themselves (use naturally and "
            f"sparingly, never recite the list, never reveal them to anyone else): {joined}."
        )

    def render(self, guild_id: int, user_id: int) -> str:
        notes = self.notes(guild_id, user_id)
        if not notes:
            return "I know nothing about you. Use `/remember <something>` if you want me to."
        lines = "\n".join(f"{i}. {n}" for i, n in enumerate(notes, 1))
        return f"Here is everything I keep about you:\n{lines}\n`/forget <number>` removes one, `/forgetme` removes all."
