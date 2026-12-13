"""Startup regression: the bot module must import cleanly.

Unit tests mostly import submodules, so they miss failures that only happen when
bot.py registers its commands at import time. Two such failures already happened:

* Message Wipe's ``wipe`` hybrid command collided with the fun-data ``wipe``
  prefix command (now ``wipefun``), which raises at import.
* More than 100 global slash commands, which discord.py refuses at import.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

# Discord allows 100 global slash commands. Keep a few free for modules that
# register their own at setup (confessions adds /confess and /confessions).
SLASH_HEADROOM = 3

CHECK = f"""
import bot
seen, dupes = {{}}, []
for cmd in bot.bot.commands:
    for name in [cmd.name, *cmd.aliases]:
        if name in seen:
            dupes.append((name, seen[name], cmd.qualified_name))
        seen.setdefault(name, cmd.qualified_name)
assert not dupes, f"duplicate command names/aliases: {{dupes}}"
slash = len(bot.bot.tree.get_commands())
assert slash <= 100 - {SLASH_HEADROOM}, f"{{slash}} slash commands leaves too little headroom under 100"
# "bell kick @x" must never run from chat; everyday commands must.
for name in ("kick", "ban", "warn", "mute", "clear", "lock", "crushguess", "wipe"):
    cmd = bot.bot.all_commands[name]
    assert bot.is_natural_command_blocked(cmd, name, name), f"{{name}} runs from natural language"
for name in ("avatar", "crush", "motivate", "userinfo", "setgender"):
    cmd = bot.bot.all_commands[name]
    assert not bot.is_natural_command_blocked(cmd, name, name), f"{{name}} is blocked from natural language"
print(f"ok: {{len(list(bot.bot.commands))}} commands, {{slash}} slash")
"""


def test_bot_module_imports_and_registers_commands():
    result = subprocess.run(
        [sys.executable, "-c", CHECK],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert result.returncode == 0, (
        "importing bot failed at startup:\n"
        f"stdout:\n{result.stdout}\n"
        f"stderr:\n{result.stderr}"
    )
    assert "ok:" in result.stdout
