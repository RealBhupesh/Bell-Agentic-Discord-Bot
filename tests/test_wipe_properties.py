"""Check selection against an unoptimized oracle. All Discord calls are simulated."""

import asyncio
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock, Mock, patch

import discord
from hypothesis import example, given, settings, strategies as st

import bot
import message_wipe as wipe
from test_message_wipe import CHANNELS, FakeChannel, msg, resolve


class WipeProperties(unittest.TestCase):
    @given(st.lists(st.tuples(st.integers(1, 6), st.integers(0, 30), st.booleans(), st.booleans()),
                    max_size=150), st.one_of(st.none(), st.integers(1, 12)), st.booleans())
    @example([(1, 1, True, False), (2, 1, True, False), (2, 0, True, False)], 2, False)
    @example([(2, 3, False, False), (3, 2, True, True), (1, 5, True, False)] * 40, 4, True)
    def test_matches_equal_stable_full_scan(self, rows, cap, keep_pins):
        groups = {}
        for mid, (cid, age, target, pinned) in enumerate(rows, 1):
            groups.setdefault(cid, []).append(msg(mid, 1 if target else 2, "needle" if mid % 5 else "skip",
                                                  age=timedelta(hours=age), pinned=pinned))
        channels = [FakeChannel(cid, messages) for cid, messages in groups.items()]
        ignore = {i for i in range(7, len(rows) + 1, 7)}
        job = wipe.WipeJob(1, 1, 2, False, wipe.WipeFilters(keywords=["needle"], include_pinned=not keep_pins), cap)
        brute = [m for c in channels for m in c.messages if m.author.id == 1 and m.id not in ignore
                 and m.content == "needle" and not (keep_pins and m.pinned)]
        expected = sorted(brute, key=lambda m: m.created_at, reverse=True)[:cap]
        asyncio.run(wipe.scan_channels(job, channels, ignore_message_ids=ignore))
        self.assertEqual([m.message_id for m in job.matches], [m.id for m in expected])

    @given(st.integers(1, 100), st.integers(1, 20))
    def test_filled_cap_skips_irrelevant_old_channels(self, cap, count):
        top = FakeChannel(1, [msg(i, age=timedelta(seconds=i)) for i in range(cap)])
        stale = [msg(i + cap, 2, age=timedelta(days=2)) for i in range(100)]
        job = wipe.WipeJob(1, 1, 2, False, wipe.WipeFilters(), cap)
        asyncio.run(wipe.scan_channels(job, [top, *[FakeChannel(i + 2, stale) for i in range(count)]]))
        self.assertEqual(job.scanned, cap + count)
        self.assertEqual(len(job.matches), cap)

    @given(st.sampled_from(list(CHANNELS)), st.booleans())
    def test_documented_channel_shorthand(self, name, exclude):
        filters = wipe.parse_filters(("-" if exclude else "") + "#" + name, resolve_channel=resolve)
        selected = filters.exclude_channel_ids if exclude else filters.channel_ids
        self.assertEqual(selected, {CHANNELS[name]})

    @given(st.sampled_from(["in:,,,", "not-in:,", "older:999999y", "newer:999999mo", "minlen:²",
                            "in:#general,,#rules", "maxlen:" + "9" * 5000, "regex:x{99999999999}"]))
    def test_invalid_filters_cannot_broaden_a_wipe(self, raw):
        with self.assertRaises(wipe.WipeFilterError):
            wipe.parse_filters(raw, resolve_channel=resolve)

    @given(st.integers(0, 301), st.integers(0, 20), st.booleans(), st.booleans())
    @settings(max_examples=40)
    @example(201, 3, False, True)
    def test_terminal_accounting_fallback_and_preview(self, recent, old, preview, fail_bulk):
        now = datetime.now(timezone.utc)
        job = wipe.WipeJob(1, 1, 2, False, wipe.WipeFilters(preview_only=preview), None)
        job.matches = [wipe.WipeMatch(1, mid, now if mid < recent else now - timedelta(days=21))
                       for mid in range(recent + old)]
        job.matches.append(wipe.WipeMatch(2, 1000, now))
        channel = FakeChannel(1, [])
        if fail_bulk:
            channel.delete_messages = AsyncMock(side_effect=discord.HTTPException(Obj(status=400, reason="old"), ""))
        for _ in range(2):
            asyncio.run(wipe.delete_matches(job, {1: channel}))
        ids = [mid for batch in channel.bulk_calls for mid in batch]
        self.assertTrue(all(mid < recent for mid in ids))
        self.assertEqual(job.failed, 0 if preview else 1)
        self.assertEqual(job.deleted, 0 if preview else recent + old)
        self.assertCountEqual(ids + channel.single_deletes, [] if preview else range(recent + old))

    @given(st.integers(1, 20))
    def test_revoking_permission_interrupts_single_deletes(self, allowed):
        job = wipe.WipeJob(1, 1, 2, False, wipe.WipeFilters(), None)
        channel = FakeChannel(1, [])
        old = datetime.now(timezone.utc) - timedelta(days=30)
        job.matches = [wipe.WipeMatch(1, mid, old) for mid in range(allowed + 5)]
        asyncio.run(wipe.delete_matches(job, {1: channel}, can_delete=lambda c: job.deleted < allowed))
        self.assertEqual(channel.single_deletes, list(range(allowed)))
        self.assertEqual(job.phase, "cancelled")


def context():
    actor, target = Mock(spec=discord.Member), Mock(spec=discord.Member)
    actor.id, actor.top_role, actor.mention = 10, 2, "<@10>"
    target.id, target.top_role, target.mention = 11, 1, "<@11>"
    members = {10: actor, 11: target}
    perms = Obj(view_channel=True, read_message_history=True, manage_messages=True)
    channel = Obj(id=20, permissions_for=lambda _: perms, send=AsyncMock())
    guild = Obj(id=1, me=Obj(id=12), owner_id=99, get_member=members.get, get_channel_or_thread={20: channel}.get,
                text_channels=[channel], threads=[], voice_channels=[], stage_channels=[])
    status = Obj(id=40, edit=AsyncMock())
    return Obj(guild=guild, author=actor, channel=channel, interaction=None, message=None,
               send=AsyncMock(return_value=status)), target, perms


class WipeAuthorization(unittest.TestCase):
    @given(st.sampled_from(["success", "audit", "role", "permission", "cancel", "preview", "expired", "edit"]))
    def test_confirmation_and_current_permissions_are_required(self, scenario):
        ctx, target, perms = context()
        events = []

        async def scan(job, *args, **kwargs):
            job.matches.append(wipe.WipeMatch(20, 42, discord.utils.utcnow()))

        async def log(guild, action, **kwargs):
            events.append("audit" if action.endswith("confirmed") else "result")
            return scenario != "audit"

        async def delete(job, *args, **kwargs):
            events.append("delete")
            job.deleted = 1

        async def decide(view):
            view.confirmed = scenario != "expired"
            if scenario == "role":
                target.top_role = ctx.author.top_role
            if scenario == "permission":
                perms.manage_messages = False
            if scenario == "cancel":
                bot.WIPE_JOBS[1].cancel_event.set()

        if scenario == "edit":
            ctx.send.return_value.edit.side_effect = discord.Forbidden(Obj(status=403, reason="gone"), "")
        with patch.object(bot.WipeConfirmView, "wait", decide), patch.object(bot, "send_mod_log", log), \
                patch.multiple(wipe, scan_channels=scan, delete_matches=delete), patch.object(bot, "WIPE_JOBS", {}):
            filters = "preview" if scenario == "preview" else ""
            asyncio.run(bot.run_message_wipe(ctx, target, "all", filters, self_service=False))
            self.assertEqual(bot.WIPE_JOBS, {})
        expected = ["audit"] if scenario in {"permission", "role", "audit"} else []
        self.assertEqual(events, ["audit", "delete", "result"] if scenario == "success" else expected)

    def test_one_job_per_server_even_during_channel_discovery(self):
        ctx, target, _ = context()
        discovery = AsyncMock()

        async def run():
            async def collect(*args, **kwargs):
                await asyncio.sleep(0)
                return [], []

            discovery.side_effect = collect
            with patch.object(bot, "collect_wipe_channels", discovery), patch.object(bot, "WIPE_JOBS", {}):
                await asyncio.gather(*(bot.run_message_wipe(ctx, target, "all", "", self_service=False)
                                       for _ in range(5)))
                self.assertEqual(bot.WIPE_JOBS, {})

        asyncio.run(run())
        self.assertEqual(discovery.await_count, 1)

    @given(st.booleans(), st.booleans())
    def test_here_is_exact_and_cannot_expand_if_missing(self, has_channel, self_service):
        ctx, _, _ = context()
        thread = Obj(id=21, parent_id=20, permissions_for=ctx.channel.permissions_for)
        ctx.guild.threads.append(thread)
        selected, _ = asyncio.run(bot.collect_wipe_channels(
            ctx.guild, wipe.WipeFilters(only_here=True), invoker=ctx.author,
            here_channel=ctx.channel if has_channel else None, self_service=self_service,
        ))
        self.assertEqual(selected, [ctx.channel] if has_channel else [])
