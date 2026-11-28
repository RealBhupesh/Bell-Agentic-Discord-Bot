"""Bridge between bot.py and the feature cogs.

``bot.py`` runs as ``__main__``, so cogs cannot import it without loading a
second copy. Instead bot.py builds a :class:`Services` object holding the
helpers cogs need and attaches it as ``bot.bell`` before extensions load.
Every field has a safe default so cogs also work in tests.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional

import discord

from .db import Database


async def _noop_mod_log(*_args: Any, **_kwargs: Any) -> None:
    return None


async def _no_ai(*_args: Any, **_kwargs: Any) -> str:
    raise RuntimeError("AI provider is not configured.")


@dataclass
class Services:
    db: Database
    prefix: str = "&"
    # send_mod_log(guild, action, *, target, moderator, reason, channel, details)
    send_mod_log: Callable[..., Awaitable[None]] = _noop_mod_log
    # ai_complete(messages, *, max_tokens, temperature, policy_key, model_override) -> str
    ai_complete: Callable[..., Awaitable[str]] = _no_ai
    # Economy: get_cash(user_id) -> float ; add_cash(user_id, delta) -> new balance
    get_cash: Optional[Callable[[int], float]] = None
    add_cash: Optional[Callable[[int, float], float]] = None
    # Engagement XP: get_xp(guild_id, user_id) -> int
    get_xp: Optional[Callable[[int, int], int]] = None
    # Catch-up summary posted to a channel: run_catchup(target, channel, hours)
    run_catchup: Optional[Callable[..., Awaitable[None]]] = None
    # Music state shared with bot.py's player
    music: dict[str, Any] = field(default_factory=dict)

    @property
    def economy_enabled(self) -> bool:
        return self.get_cash is not None and self.add_cash is not None


def get_services(bot: discord.Client) -> Services:
    services = getattr(bot, "bell", None)
    if services is None:
        raise RuntimeError("bot.bell services are not attached")
    return services
