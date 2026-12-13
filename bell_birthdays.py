"""Birthdays: members add their own, Bell wishes them once a year in a channel."""

from __future__ import annotations

import calendar
import re
from datetime import date
from pathlib import Path

from bell_store import JsonStore

STATE_FILENAME = "bell_birthdays.json"
MONTHS = {m.lower(): i for i, m in enumerate(calendar.month_name) if m}
MONTHS.update({m.lower(): i for i, m in enumerate(calendar.month_abbr) if m})
MONTHS["sept"] = 9

WISHES = (
    "Happy birthday {mention}! Another year of terrible decisions, now with cake.",
    "{mention}, it's your birthday. Everyone say something nice, I'll wait. Happy birthday!",
    "Happy birthday {mention}! You're one year older and still not the oldest here. Enjoy it.",
    "{mention} leveled up today. Happy birthday, and may your lag be low.",
)


def parse_day_month(text: str) -> tuple[int, int] | None:
    """'14 mar', 'march 14', '14/03', '14-3' (day first). Year is never asked."""
    t = (text or "").strip().lower().replace(",", " ")
    m = re.fullmatch(r"(\d{1,2})\s*[/.\-]\s*(\d{1,2})", t)
    if m:
        day, month = int(m.group(1)), int(m.group(2))
    else:
        m = re.fullmatch(r"(\d{1,2})(?:st|nd|rd|th)?\s+([a-z]+)", t)
        if m and m.group(2) in MONTHS:
            day, month = int(m.group(1)), MONTHS[m.group(2)]
        else:
            m = re.fullmatch(r"([a-z]+)\s+(\d{1,2})(?:st|nd|rd|th)?", t)
            if not (m and m.group(1) in MONTHS):
                return None
            day, month = int(m.group(2)), MONTHS[m.group(1)]
    if not 1 <= month <= 12 or not 1 <= day <= calendar.monthrange(2024, month)[1]:
        return None
    return day, month


def celebrates_on(day: int, month: int, today: date) -> bool:
    """Feb 29 birthdays are celebrated on Feb 28 in non-leap years."""
    if (day, month) == (29, 2) and not calendar.isleap(today.year):
        return (today.day, today.month) == (28, 2)
    return (today.day, today.month) == (day, month)


class BirthdayStore(JsonStore):
    def __init__(self, path: Path):
        super().__init__(path, {"birthdays": {}, "channels": {}, "announced": {}})

    @staticmethod
    def _key(guild_id: int, user_id: int) -> str:
        return f"{guild_id}:{user_id}"

    def set_birthday(self, guild_id: int, user_id: int, day: int, month: int) -> bool:
        self.data["birthdays"][self._key(guild_id, user_id)] = [day, month]
        return self.save()

    def clear(self, guild_id: int, user_id: int) -> bool:
        existed = self.data["birthdays"].pop(self._key(guild_id, user_id), None) is not None
        self.save()
        return existed

    def get(self, guild_id: int, user_id: int) -> tuple[int, int] | None:
        raw = self.data["birthdays"].get(self._key(guild_id, user_id))
        return (raw[0], raw[1]) if raw else None

    def set_channel(self, guild_id: int, channel_id: int | None) -> bool:
        if channel_id is None:
            self.data["channels"].pop(str(guild_id), None)
        else:
            self.data["channels"][str(guild_id)] = channel_id
        return self.save()

    def channel(self, guild_id: int) -> int | None:
        value = self.data["channels"].get(str(guild_id))
        return value if isinstance(value, int) else None

    def due(self, guild_id: int, today: date) -> list[int]:
        """Users to wish today who were not already wished this year."""
        users = []
        for key, (day, month) in self.data["birthdays"].items():
            gid, uid = key.split(":")
            if int(gid) != guild_id or not celebrates_on(day, month, today):
                continue
            if self.data["announced"].get(key) == today.year:
                continue
            users.append(int(uid))
        return users

    def mark_announced(self, guild_id: int, user_id: int, year: int) -> None:
        self.data["announced"][self._key(guild_id, user_id)] = year
        self.save()

    def upcoming(self, guild_id: int, today: date, limit: int = 5) -> list[tuple[int, int, int]]:
        """(user_id, day, month) for the next birthdays, soonest first."""
        rows = []
        for key, (day, month) in self.data["birthdays"].items():
            gid, uid = key.split(":")
            if int(gid) != guild_id:
                continue
            for year in (today.year, today.year + 1):
                try:
                    when = date(year, month, day)
                except ValueError:
                    when = date(year, 2, 28)
                if when >= today:
                    rows.append(((when - today).days, int(uid), day, month))
                    break
        rows.sort()
        return [(uid, d, m) for _, uid, d, m in rows[:limit]]


def wish_for(user_id: int, index: int) -> str:
    return WISHES[index % len(WISHES)].format(mention=f"<@{user_id}>")
