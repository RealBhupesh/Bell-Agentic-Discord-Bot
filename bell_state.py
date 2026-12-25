"""Small JSON documents shared by Bell's offline settings and Discord handlers."""

from __future__ import annotations

import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile


def read_dict(path: Path) -> dict | None:
    """An empty object is valid. Only absent or unreadable state needs recovery."""
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def atomic_write(path: Path, text: str) -> None:
    """Publish one complete document or raise, preserving the old file on failure."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False)
    try:
        with temp:
            temp.write(text)
        os.replace(temp.name, path)
    except BaseException:
        Path(temp.name).unlink(missing_ok=True)
        raise


class OptOutSettings:
    """Store member IDs by guild. A failed opt-out still applies in this process."""

    def __init__(self, path: Path):
        self.path = Path(path)
        stored = read_dict(self.path) or {}
        opt_out = stored.get("opt_out")
        self.data = {"opt_out": {}}
        if isinstance(opt_out, dict):
            self.data["opt_out"] = {
                guild: sorted({uid for uid in users if type(uid) is int})
                for guild, users in opt_out.items() if isinstance(users, list)
            }
        self._load_settings(stored)

    def _load_settings(self, stored: dict) -> None:
        raise NotImplementedError

    def _save(self) -> bool:
        try:
            atomic_write(self.path, json.dumps(self.data, indent=2))
            return True
        except OSError:
            return False

    def opted_out(self, guild_id: int | None, user_id: int) -> bool:
        return user_id in self.data["opt_out"].get(str(guild_id), ())

    def opted_out_set(self, guild_id: int) -> set[int]:
        return set(self.data["opt_out"].get(str(guild_id), ()))

    def set_opt_out(self, guild_id: int, user_id: int, value: bool) -> bool:
        users = self.opted_out_set(guild_id)
        if value:
            users.add(user_id)
        else:
            users.discard(user_id)
        self.data["opt_out"][str(guild_id)] = sorted(users)
        return self._save()
