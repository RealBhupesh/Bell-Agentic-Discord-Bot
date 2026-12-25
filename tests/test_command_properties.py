"""Exercise Discord's command dispatcher and history/session regressions offline."""

import asyncio
import unittest
from collections import defaultdict
from contextlib import nullcontext
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock, Mock, patch

import discord
from discord.ext import commands
from hypothesis import example, given, settings, strategies as st

import bot


class CommandProperties(unittest.TestCase):
    @given(st.lists(st.text("abc  測試🙂", min_size=1, max_size=20).filter(str.strip), min_size=1, max_size=12))
    @example(list("abcdefghij"))
    def test_poll_reactions_are_valid_keycaps_matching_the_display(self, options):
        poll = Obj(add_reaction=AsyncMock())
        ctx = Obj(author="tester", send=AsyncMock(return_value=poll))
        asyncio.run(bot.poll_command.callback(ctx, text="Question | " + " | ".join(options)))
        if not 2 <= len(options) <= 10:
            self.assertNotIn("embed", ctx.send.await_args.kwargs)
            poll.add_reaction.assert_not_awaited()
            return
        expected = ["1️⃣", "2️⃣", "3️⃣", "4️⃣", "5️⃣", "6️⃣", "7️⃣", "8️⃣", "9️⃣", "🔟"][:len(options)]
        lines = ctx.send.await_args.kwargs["embed"].description.splitlines()[2:]
        self.assertEqual(lines, [f"{e} {s.strip()}" for e, s in zip(expected, options)])
        self.assertEqual([call.args[0] for call in poll.add_reaction.await_args_list], expected)

    @given(st.sampled_from([("automod", "automod"), ("autoloops", "auto_loops"), ("questmode", "quest_mode"),
                            ("modguard", "modguard"), ("engagementlimits", "engagement_limits"),
                            ("escalation", "moderation_escalation")]),
           st.booleans(), st.booleans(),
           st.sampled_from(["", "status", "STATE", "toggle", "on", " OFF ", "invalid", "1", "0", "enabled", "disable"]))
    @example(("automod", "automod"), True, True, "")
    @example(("questmode", "quest_mode"), True, True, "")
    def test_server_switches_check_permissions_before_writing(self, switch, before, moderator, mode):
        command, name = switch
        key = name + "_enabled"
        getter = getattr(bot, f"get_guild_{key}")
        author = Mock(spec=discord.Member, guild_permissions=discord.Permissions(manage_messages=moderator))
        ctx = Obj(guild=Obj(id=1), author=author, send=AsyncMock(), channel=Obj())
        config = {"1": {key: before}, "2": {key: not before}}
        action = mode.strip().lower()
        changes = {"on": True, "enabled": True, "1": True, "off": False, "disable": False, "0": False}
        if command == "automod":
            changes.update({"toggle": not before, "": not before})
        writes = moderator and action in changes
        with patch.multiple(bot, MOD_CONFIG_CACHE=config, MOD_CONFIG_CACHE_TS=bot.time.monotonic(),
                            write_json=Mock(return_value=True), send_mod_log=AsyncMock()):
            asyncio.run(bot.bot.get_command(command).callback(ctx, mode))
            self.assertEqual(getter(1), changes[action] if writes else before)
            self.assertEqual(getter(2), not before)
            self.assertEqual(bot.write_json.call_count, int(writes))
            self.assertEqual(bot.send_mod_log.await_count, int(writes and command == "automod"))
            ctx.send.assert_awaited_once()
            if not moderator:
                self.assertIn("Only moderators", ctx.send.await_args.args[0])

    @settings(max_examples=30, deadline=None)
    @given(st.integers(1, 500), st.booleans(), st.booleans())
    @example(10, False, True)
    @example(20, True, False)
    def test_conversational_clear_uses_channel_permissions(self, amount, allowed, other_mod):
        actor = Mock(spec=discord.Member, id=7, bot=False)
        actor.guild_permissions = discord.Permissions(manage_channels=other_mod)
        permissions = discord.Permissions(manage_messages=allowed, manage_channels=other_mod)
        channel = Obj(id=8, type=discord.ChannelType.text, permissions_for=lambda _: permissions,
                      purge=AsyncMock(return_value=[]), send=AsyncMock())
        msg = Obj(author=actor, guild=Obj(id=9), channel=channel, _state=bot.bot._connection,
                  attachments=[], id=10, content=f"bell please clear {amount} messages")
        shortcut = bot._conversation_shortcut(msg.content)
        self.assertEqual(shortcut, f"clear {amount}")
        with patch.object(bot.bot._connection, "user", Obj(id=99)), patch.object(bot.bot, "dispatch") as dispatch, \
                patch.object(commands.Context, "send", AsyncMock()), patch.object(bot, "send_mod_log", AsyncMock()):
            self.assertTrue(asyncio.run(bot.try_invoke_addressed_command(msg, shortcut)))
        if allowed:
            channel.purge.assert_awaited_once_with(limit=amount + 1)
        else:
            channel.purge.assert_not_awaited()
            errors = [call.args[-1] for call in dispatch.call_args_list if call.args[0] == "command_error"]
            self.assertTrue(any(isinstance(error, commands.MissingPermissions) for error in errors))
        self.assertTrue(msg.content.startswith("bell "))

    @given(st.sampled_from(["ban", "kick"]), st.sampled_from(["", "!", "&", "."]))
    def test_blocked_commands_cannot_run_through_addressing(self, action, punctuation):
        message = Obj(author=Obj(id=1), channel=Obj(send=AsyncMock()), _state=bot.bot._connection, content="original")
        with patch.object(bot.bot._connection, "user", Obj(id=99)), patch.object(bot.bot, "invoke", AsyncMock()) as invoke:
            self.assertTrue(asyncio.run(bot.try_invoke_addressed_command(message, punctuation + action + " 123")))
            invoke.assert_not_awaited()
        self.assertEqual(message.content, "original")

    @given(st.integers(0, 5), st.integers(0, 5), st.integers(0, 5), st.booleans(), st.booleans())
    def test_timeout_checks_both_role_hierarchies(self, actor, target, me, owner, remove):
        guild = Obj(me=Obj(top_role=me, guild_permissions=Obj(moderate_members=True)), owner_id=1 if owner else 99)
        ctx = Obj(author=Obj(id=1, top_role=actor), guild=guild, channel=Obj(), send=AsyncMock())
        member = Obj(bot=False, id=2, top_role=target, timeout=AsyncMock(), mention="<@2>")
        with patch.object(bot, "send_mod_log", AsyncMock()):
            asyncio.run(bot._change_timeout(ctx, member, "test", None if remove else 3))
        self.assertEqual(member.timeout.await_count, int(target < me and (owner or target < actor)))

    @given(st.lists(st.tuples(st.booleans(), st.booleans()), max_size=40))
    def test_bot_cleanup_keeps_every_human_post(self, authors):
        posts = [Obj(author=Obj(bot=is_bot), webhook_id=77 if webhook else None) for is_bot, webhook in authors]

        async def purge(*, limit, check, bulk):
            self.assertFalse(bulk)
            self.assertEqual(limit, 20)
            return [post for post in posts[:limit] if check(post)]

        actual = asyncio.run(bot.purge_recent_bot_webhook_messages(Obj(purge=purge)))
        self.assertEqual(actual, sum(is_bot or webhook for is_bot, webhook in authors[:20]))

    @given(st.integers(1, 6), st.integers(0, 7))
    def test_voice_handshake_retries_are_bounded(self, retries, failures):
        vc = Obj(is_connected=lambda: True)
        channel = Obj(connect=AsyncMock(side_effect=[RuntimeError("4006")] * failures + [vc]))
        ctx = Obj(guild=Obj(id=3, voice_client=None), send=AsyncMock(),
                  author=Mock(spec=discord.Member, voice=Obj(channel=channel)))
        with patch.object(bot, "VOICE_CONNECT_RETRIES", retries), patch.object(bot.asyncio, "sleep", AsyncMock()), \
                patch("builtins.print"):
            result = asyncio.run(bot.ensure_voice_connection(ctx))
        self.assertIs(result, vc if failures < retries else None)
        self.assertEqual(channel.connect.await_count, min(retries, failures + 1))
        self.assertEqual(ctx.send.await_count, int(failures >= retries))


class SessionProperties(unittest.TestCase):
    @given(st.lists(st.tuples(st.integers(1, 3), st.integers(1, 3), st.text(max_size=12)), max_size=50),
           st.integers(1, 8))
    def test_chat_history_keeps_only_complete_turns_in_scope(self, turns, limit):
        chat, direct = defaultdict(list), defaultdict(list)
        expected = defaultdict(list)
        with patch.multiple(bot, AI_MAX_HISTORY=limit, AI_CHAT_CACHE=chat):
            for channel, uid, prompt in turns:
                bot.append_ai_history(channel, prompt, "reply")
                bot.append_conversation_history(direct, (channel, uid), prompt, "reply")
                for key in (channel, (channel, uid)):
                    expected[key].extend([{"role": "user", "content": prompt}, {"role": "assistant", "content": "reply"}])
        self.assertEqual({**chat, **direct}, {key: history[-2 * limit:] for key, history in expected.items()})

    @given(st.integers(1, 90), st.integers(0, 6000))
    @example(1, 60)
    @example(1, 61)
    def test_argument_expiry_and_scope(self, minutes, elapsed):
        with patch.multiple(bot, ARGUMENT_MODE_TIMEOUT_MINUTES=minutes, ARGUMENT_MODE_SESSIONS={}), \
                patch.object(bot, "time", Obj(monotonic=lambda: now)):
            now = 0
            bot.start_argument_session(1, 2, "Testing", "PRO")
            now = elapsed
            self.assertIsNone(bot.get_argument_session(2, 1))
            self.assertEqual(bot.get_argument_session(1, 2) is not None, elapsed <= minutes * 60)
            bot.stop_argument_session(1, 2)
            self.assertIsNone(bot.get_argument_session(1, 2))

    @given(st.booleans())
    def test_stale_argument_reply_cannot_stop_new_session(self, restart):
        channel = Mock(spec=discord.TextChannel, id=10, send=AsyncMock(), typing=nullcontext)
        message = Obj(channel=channel, author=Mock(spec=discord.Member, id=1), guild=Obj(), content="next point")

        async def interrupted(*args, **kwargs):
            bot.stop_argument_session(10, 1)
            if restart:
                bot.start_argument_session(10, 1, "new topic", "ANTI")
            return "outdated reply"

        with patch.multiple(bot, ARGUMENT_MODE_SESSIONS={}, ARGUMENT_MODE_MAX_TURNS=1, request_fun_ai=interrupted):
            bot.start_argument_session(10, 1, "old topic", "PRO")
            self.assertTrue(asyncio.run(bot.handle_active_argument_mode_turn(message)))
            self.assertEqual(bool(bot.get_argument_session(10, 1)), restart)
        channel.send.assert_not_awaited()

    @given(st.integers(1, 9), st.integers(1, 30))
    def test_vibe_context_finds_newest_turns_and_their_replies(self, count, gap):
        rows = []
        for i in range(200):
            rows.extend([
                Obj(id=2*i, clean_content=f"post {i}", author=Obj(id=1, bot=False), mentions=[], reference=None),
                Obj(id=2*i+1, clean_content=f"reply {i}", author=Obj(id=2, bot=False), mentions=[],
                    reference=Obj(message_id=2*i) if i % gap == 0 else None),
            ])

        async def history(*, limit, oldest_first):
            for msg in (rows if oldest_first else rows[::-1])[:limit]:
                yield msg

        own, replies = asyncio.run(bot.collect_vibe_context(Obj(history=history), 1, count))
        self.assertEqual(own, [f"post {i}" for i in range(200 - count, 200)])
        self.assertTrue(replies)
        self.assertEqual(replies[-1], f"reply {199 - 199 % gap}")
