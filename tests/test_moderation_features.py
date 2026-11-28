import asyncio
import random
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import discord
from discord.ext import commands

from features.antiraid import JoinRateDetector, plan_lockdown, should_punish
from features.db import Database
from features.eventlog import EVENT_TYPES, enabled_events, find_used_invite, toggle_event
from features.selfroles import menu_changes, parse_max, role_block_reason
from features.services import Services
from features.tickets import build_transcript, format_transcript_line, ticket_channel_name
from features.verification import (
    CAPTCHA_ALPHABET,
    CaptchaTracker,
    account_too_new,
    generate_code,
)


# -- tickets ---------------------------------------------------------------
def test_transcript_line_and_build():
    ts = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
    line = format_transcript_line("bob (1)", ts, "hello", ["https://x/a.png"])
    assert line == "[2026-01-02 03:04:05 UTC] bob (1): hello [attachment: https://x/a.png]"
    assert format_transcript_line("a", ts, "", []).endswith("a:")
    text = build_transcript("Header", [line])
    assert text.startswith("Header\n---") and line in text
    assert "(no messages)" in build_transcript("H", [])


def test_ticket_channel_name():
    assert ticket_channel_name("Cool User!!", 7) == "ticket-0007-cool-user"


# -- selfroles -------------------------------------------------------------
def test_role_block_reason():
    base = dict(managed=False, is_default=False, bot_top=10, invoker_top=8, invoker_is_owner=False)
    assert role_block_reason(position=5, **base) is None
    assert "highest role" in role_block_reason(position=10, **base)
    assert "your" in role_block_reason(position=9, **base)
    assert role_block_reason(position=9, **{**base, "invoker_is_owner": True}) is None
    assert "managed" in role_block_reason(position=1, **{**base, "managed": True})
    assert "@everyone" in role_block_reason(position=0, **{**base, "is_default": True})


def test_menu_changes():
    add, remove = menu_changes([1, 2, 3], [2, 3, 99], {1, 2, 50})
    assert add == [3] and remove == [1]
    assert menu_changes([1, 2], [], {1, 2}) == ([], [1, 2])


def test_parse_max():
    assert parse_max("max:3") == 3
    assert parse_max("MAX:0") == 0
    assert parse_max("three") is None


# -- event log -------------------------------------------------------------
def test_find_used_invite():
    assert find_used_invite({"a": 1, "b": 2}, {"a": 2, "b": 2}) == "a"
    assert find_used_invite({"a": 1}, {"a": 1, "new": 1}) == "new"
    assert find_used_invite({"a": 1, "b": 0}, {"a": 2, "b": 1}) is None  # ambiguous
    assert find_used_invite({"a": 4, "b": 1}, {"b": 1}) == "a"  # max-uses invite vanished
    assert find_used_invite({"a": 1}, {"a": 1}) is None


def test_event_toggles():
    assert enabled_events(None) == set(EVENT_TYPES)
    new, now = toggle_event(None, "voice")
    assert not now and "voice" not in new
    new, now = toggle_event(new, "voice")
    assert now and "voice" in new
    assert enabled_events(["bogus", "edits"]) == {"edits"}


# -- verification ----------------------------------------------------------
def test_generate_code():
    code = generate_code(random.Random(1))
    assert len(code) == 5 and all(c in CAPTCHA_ALPHABET for c in code)
    assert not set("0O1I") & set(CAPTCHA_ALPHABET)


def test_captcha_tracker_flow():
    t = CaptchaTracker(max_failures=3, cooldown=300, ttl=60)
    key = (1, 2)
    t.issue(key, "ABCDE", now=0)
    assert t.check(key, "abcde ", now=1) == "ok"
    assert t.check(key, "ABCDE", now=2) == "expired"  # consumed
    t.issue(key, "ABCDE", now=10)
    assert t.check(key, "x", 11) == "wrong"
    assert t.check(key, "x", 12) == "wrong"
    assert t.check(key, "x", 13) == "locked"
    assert t.cooldown_left(key, 14) > 0
    assert t.check(key, "ABCDE", 20) == "locked"
    t.issue(key, "ZZZZZ", now=400)
    assert t.check(key, "ZZZZZ", 401) == "ok"
    t.issue(key, "QQQQQ", now=500)
    assert t.check(key, "QQQQQ", 600) == "expired"


def test_account_too_new():
    assert account_too_new(2, 7)
    assert not account_too_new(10, 7)
    assert not account_too_new(0, 0)


# -- anti-raid -------------------------------------------------------------
def test_join_rate_detector():
    d = JoinRateDetector(threshold=3, window=10)
    assert not d.record(0)
    assert not d.record(5)
    assert d.record(9)  # 3 within 10s
    assert not d.record(10)  # reset after firing
    d2 = JoinRateDetector(threshold=3, window=10)
    assert not d2.record(0) and not d2.record(11) and not d2.record(30)


def test_plan_lockdown_skips_already_denied():
    plan = plan_lockdown([(1, None, None), (2, False, None), (3, True, False)])
    assert plan == [[1, None, None], [3, True, False]]


def test_should_punish():
    assert should_punish("kick", True, 1, 7)
    assert not should_punish("kick", False, 1, 7)
    assert not should_punish("none", True, 1, 7)
    assert not should_punish("timeout", True, 30, 7)


# -- extensions load -------------------------------------------------------
def test_extensions_load():
    async def run():
        bot = commands.Bot(command_prefix="&", intents=discord.Intents.default())
        bot.bell = Services(db=Database(":memory:"))
        for name in ("tickets", "selfroles", "eventlog", "verification", "antiraid"):
            await bot.load_extension(f"features.{name}")
        for cmd in ("ticket", "roles", "logs", "invites", "verify", "antiraid", "lockdown"):
            assert bot.get_command(cmd) is not None, cmd
        for cog in bot.cogs.values():
            assert isinstance(cog.FEATURE_NAME, str)
        await bot.close()

    asyncio.run(run())
