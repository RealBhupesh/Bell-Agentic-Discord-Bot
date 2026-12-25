"""Compare optimized indexes with full scans, including history page boundaries."""

import asyncio
import time
import unittest
from collections import Counter, defaultdict, deque, OrderedDict
from datetime import datetime, timezone
from types import SimpleNamespace as Obj
from unittest.mock import patch

import discord
from hypothesis import example, given, settings, strategies as st

import bot


INDEXES = ("aicrush", "altfinder", "socialintel")


def member(guild, uid):
    user = {"id": str(uid), "username": f"alex{uid}", "avatar": None, "discriminator": "0"}
    return discord.Member(data={"user": user, "roles": [], "flags": 0, "joined_at": None},
                          guild=guild, state=bot.bot._connection)


def isolated_indexes():
    overrides = dict(
        AICRUSH_MESSAGE_AUTHOR_CACHE=OrderedDict(), AICRUSH_ALIAS_CACHE={}, _BACKFILL_LOCKS=defaultdict(asyncio.Lock),
        MOD_CONFIG_CACHE={}, MOD_CONFIG_CACHE_TS=time.monotonic(),
    )
    for name in INDEXES:
        overrides[name.upper() + "_STATE"] = {"guilds": {}}
        overrides[name.upper() + "_STATE_DIRTY"] = False
        overrides[name.upper() + "_RESULT_CACHE"] = defaultdict(dict)
        overrides[name.upper() + "_CHANNEL_RECENT_AUTHORS"] = defaultdict(lambda: deque(maxlen=80))
    return patch.multiple(bot, **overrides)


def slow_aliases(guild, content, author, direct):
    tokens, phrases = defaultdict(set), defaultdict(set)
    for user in guild.members:
        if user.bot:
            continue
        aliases = bot._build_member_aicrush_aliases(user)
        for token in aliases["tokens"]:
            tokens[token].add(user.id)
        for phrase in aliases["phrases"]:
            phrases[phrase].add(user.id)
    hits = Counter()
    for token, ids in tokens.items():
        if len(ids) <= 2 and token in content.split():
            for uid in ids:
                hits[uid] += 35 if len(ids) == 1 else 18
    for phrase, ids in phrases.items():
        if len(ids) <= 2 and len(phrase) >= 4 and phrase in content:
            for uid in ids:
                hits[uid] += 75 if len(ids) == 1 else 40
    return {i: v / 100 for i, v in hits.items() if v >= 35 and i != author and i not in direct}


class IndexProperties(unittest.TestCase):
    @given(st.lists(st.integers(0, 100), min_size=1, max_size=35),
           st.sets(st.integers(1, 35)), st.integers(1, 15))
    @settings(max_examples=35)
    def test_report_shortlist_matches_full_stable_sort(self, activity, suspects, limit):
        def profile(count):
            return {"message_count": count, "samples": ["line"], "active_hours": {"0": 1, "²": 1}}

        target = profile(80)
        ctx = bot.AltFinderContext(target, bot._altfinder_user_metrics(target), 80, {},
                                   {uid: profile(n) for uid, n in enumerate(activity, 1)}, set(), list(suspects))
        scores = sorted(bot._altfinder_candidate_scores(ctx), reverse=True,
                        key=lambda row: (row["is_suspect"], row["heuristic_score"],
                                         row["evidence_density"], row["metadata_similarity"]))
        shortlist = bot.build_altfinder_candidate_pool(Obj(), Obj(), ctx, limit)
        expected = scores[:max(limit, bot.ALTFINDER_MAX_RESULTS + 3)]
        self.assertEqual([r["candidate_id"] for r in shortlist], [r["candidate_id"] for r in expected])
        for row in shortlist:
            self.assertEqual(row["common_hours"], [0])
            self.assertEqual(row["target_texture"], "line")

    @given(st.sets(st.integers(2, 24), max_size=12), st.sets(st.integers(2, 24), max_size=8))
    @settings(max_examples=25)
    def test_former_members_are_limited_to_moderator_reports(self, current, history):
        guild = Obj(id=5)
        members = {uid: member(guild, uid) for uid in current | {1}}
        guild.members, guild.get_member = list(members.values()), members.get
        with isolated_indexes():
            for getter in (bot.get_guild_altfinder_state, bot.get_guild_socialintel_state):
                state = getter(guild.id)
                for uid in current | history | {1}:
                    state["users"][str(uid)] = {"message_count": 12}
            profile = bot.collect_altfinder_context(guild, members[1])
            social = bot.collect_socialintel_context(guild, members[1])
            self.assertEqual(set(profile.candidate_rows), current | history)
            self.assertEqual(set(social.candidate_rows), current)
            bot.build_socialintel_duo_candidate_pool(guild, members[1], social, 10)
            self.assertEqual(bot.get_guild_socialintel_state(guild.id)["pairs"], {})
            social.target_row["active_hours"]["3"] = 1
            self.assertEqual(profile.target_row["active_hours"], {})

    @given(st.text("abcdef", min_size=4, max_size=12))
    def test_member_rename_invalidates_the_warm_alias_index(self, nickname):
        guild = Obj(id=5)
        before, after = member(guild, 1), member(guild, 1)
        after.nick = nickname
        with isolated_indexes():
            guild.members = [before]
            bot.get_guild_aicrush_alias_index(guild)
            guild.members = [after]
            asyncio.run(bot.on_member_update(before, after))
            self.assertIn(nickname, bot.get_guild_aicrush_alias_index(guild)["phrase_map"])
            guild.members = []
            self.assertFalse(bot.get_guild_aicrush_alias_index(guild)["phrase_map"])

    @given(st.lists(st.text("abcde123é. _", min_size=1, max_size=13), min_size=1, max_size=16),
           st.text("abcde123 ", max_size=20), st.sets(st.integers(1, 16)))
    @example(["abcd", "abcd", "abcd", "abcde", "abcdeé", "aabcde", "abcd e"], "aabcdeee", {1})
    def test_name_hits_equal_full_scan(self, names, text, direct):
        guild = Obj(id=5, members=[
            Obj(name=name, display_name=name[::-1], bot=i % 7 == 0, id=i) for i, name in enumerate(names, 1)
        ])
        content = bot.normalize_aicrush_text(" ".join([text, *names[::2], text, names[0]]))
        with patch.object(bot, "AICRUSH_ALIAS_CACHE", {}):
            hits = bot._aicrush_extract_name_hit_targets(guild, 2, content, direct_target_ids=direct)
        self.assertEqual(hits, slow_aliases(guild, content, 2, direct))

    @settings(max_examples=45, deadline=None)
    @given(st.lists(st.integers(1, 5000), min_size=1, max_size=25, unique=True))
    @example([10, 2, 4])
    def test_out_of_order_updates_preserve_bounds_and_newest_question(self, ids):
        guild = Obj(id=19)
        author = member(guild, 1)
        guild.members = [author]
        channel = Obj(id=18, name="chat")
        with isolated_indexes():
            for mid in ids:
                msg = Obj(id=mid, author=author, guild=guild, channel=channel, reference=None,
                          clean_content=f"Would you like to play round {mid}?", mentions=[author], attachments=[],
                          created_at=datetime.fromtimestamp(mid, timezone.utc))
                for name in INDEXES:
                    impacted = getattr(bot, f"index_{name}_message")(msg, backfill=True)
                    self.assertEqual(impacted, {author.id})
            for name in INDEXES:
                state = getattr(bot, f"get_guild_{name}_state")(guild.id)
                row = state["channels"]["18"]
                self.assertEqual((row["earliest_message_id"], row["latest_message_id"]), (min(ids), max(ids)))
                self.assertEqual(row["last_message_ts"], max(ids))
                self.assertEqual(state["meta"]["messages_indexed"], len(ids))
                self.assertEqual(state["users"]["1"]["message_count"], len(ids))
                if name == "socialintel":
                    self.assertEqual(row["last_open_question_ts"], max(ids))
                    self.assertTrue(row["last_open_question_text"].endswith(f"round {max(ids)}?"))

    @given(st.lists(st.tuples(st.integers(1, 10), st.integers(0, 200_000)), max_size=60))
    def test_copresence_respects_time_window_and_excludes_self(self, events):
        recent = defaultdict(deque)
        msg = Obj(guild=Obj(id=1), channel=Obj(id=5), author=Obj(id=1), mentions=[], reference=None)
        recent[1, 5].extend((ts, uid) for uid, ts in events)
        actual = bot._interaction_targets(msg, recent, 100_000, 12)
        expected = {uid for uid, ts in events if uid != 1 and 0 <= 100_000 - ts <= bot.AICRUSH_CHANNEL_RECENT_WINDOW_SECONDS}
        self.assertEqual(set(actual["copresence"]), expected)


class History:
    id = 11
    name = "chat"

    def __init__(self, bots):
        self.rows = [Obj(id=i, author=Obj(bot=is_bot), created_at=i) for i, is_bot in enumerate(bots, 1)]
        self.fetches = []

    async def history(self, limit, before=None):
        await asyncio.sleep(0)
        rows = [m for m in reversed(self.rows) if not before or m.id < before.id][:limit]
        self.fetches.append([m.id for m in rows])
        for message in rows:
            yield message


class HistoryProperties(unittest.TestCase):
    @settings(max_examples=60, deadline=None)
    @given(st.lists(st.booleans(), max_size=130), st.integers(1, 100), st.sampled_from(INDEXES))
    @example([False] + [True] * 50, 50, "aicrush")
    @example([False, False, True, False, True], 2, "socialintel")
    def test_concurrent_backfills_obey_raw_budget_and_eventually_reach_every_human(self, bots, budget, name):
        channel, guild, seen = History(bots), Obj(id=99), []
        run = getattr(bot, f"run_{name}_backfill")

        def capture(msg, *, backfill):
            self.assertTrue(backfill)
            seen.append(msg.id)
            return set()

        async def scan():
            state = getattr(bot, f"get_guild_{name}_state")(guild.id)
            state["channels"]["45"] = {"fully_scanned": True}
            empty = await run(guild, message_budget=0)
            self.assertEqual(empty["channels_fully_scanned"], 0)
            self.assertFalse(channel.fetches)
            reports = await asyncio.gather(*(run(guild, message_budget=budget) for _ in range(len(bots) // budget + 2)))
            self.assertTrue(all(row["fetched_messages"] <= budget for row in reports))
            self.assertEqual(reports[-1]["channels_fully_scanned"], 1)
            self.assertEqual(reports[-1]["channels_considered"], 1)

        with isolated_indexes(), patch.multiple(
            bot, get_readable_text_channels=lambda _: [channel], get_readable_social_channels=lambda _: [channel],
            AICRUSH_SCAN_PER_CHANNEL=50, AICRUSH_SCAN_PAUSE_SECONDS=0, **{f"index_{name}_message": capture},
        ):
            asyncio.run(scan())
        self.assertCountEqual(seen, [m.id for m in channel.rows if not m.author.bot])
        self.assertEqual([i for page in channel.fetches for i in page], list(range(len(bots), 0, -1)))

    def test_cancelled_scan_does_not_publish_unindexed_cursor(self):
        class CancelledHistory(History):
            async def history(self, limit, before=None):
                if before:
                    raise asyncio.CancelledError
                async for msg in super().history(limit, before):
                    yield msg

        channel, guild = CancelledHistory([False] * 51), Obj(id=99)
        with isolated_indexes(), patch.multiple(bot, get_readable_text_channels=lambda _: [channel],
                                                 AICRUSH_SCAN_PER_CHANNEL=50, AICRUSH_SCAN_PAUSE_SECONDS=0):
            with self.assertRaises(asyncio.CancelledError):
                asyncio.run(bot.run_aicrush_backfill(guild))
            state = bot.get_guild_aicrush_state(guild.id)
            self.assertFalse(state["channels"]["11"]["before_message_id"])
            self.assertEqual(state["meta"]["messages_indexed"], 0)


class WindowProperties(unittest.TestCase):
    @given(st.integers(0, 70), st.integers(1, 40), st.integers(1, 40))
    @example(65, 5, 1)
    def test_same_minute_cutoffs_limits_and_last_message(self, n, limit, second):
        guild = Obj(id=51)
        channel = Obj(id=5, guild=guild)
        user = Obj(id=9, display_name="User", bot=False)
        rows = [Obj(id=i, author=user, channel=channel, mentions=[], reference=None, attachments=[],
                    created_at=datetime.fromtimestamp(i, timezone.utc), clean_content=f"message {i}")
                for i in range(1, n + 1)]
        calls = []

        async def history(*, limit, after, oldest_first):
            calls.append((limit, after))
            eligible = [m for m in rows if after is None or m.created_at > after]
            for msg in (eligible if oldest_first else eligible[::-1])[:limit]:
                yield msg

        async def check():
            for cutoff in (second, 0, 59):
                after = datetime.fromtimestamp(cutoff, timezone.utc)
                window = await bot.get_channel_window_cached(channel, after=after, scan_limit=limit)
                self.assertEqual([m.message_id for m in window], [m.id for m in rows[-limit:] if m.id > cutoff])
            self.assertEqual(len(calls), 1)
            for cap in (1, limit):
                window = await bot.get_guild_window_cached(guild, full_history_scan=False, scan_per_channel=80,
                                                          max_history_messages=cap, pause_every=0, pause_seconds=0)
                self.assertEqual([m.message_id for m in window], [m.id for m in rows[-cap:]])
            lines = await bot.collect_recent_channel_transcript(channel, limit, exclude_message_ids={n})
            self.assertEqual(lines, [f"User: message {m.id}" for m in rows[:-1][-limit:]])

        channel.history = history
        with patch.multiple(bot, MESSAGE_WINDOW_CACHE={}, get_readable_text_channels=lambda _: [channel]):
            asyncio.run(check())

    def test_eviction_does_not_split_a_load_in_progress(self):
        async def check():
            started, ready = asyncio.Event(), asyncio.Event()
            calls = []

            async def slow():
                calls.append("slow")
                started.set()
                await ready.wait()
                return [1]

            async def fast():
                return [2]

            first = asyncio.create_task(bot._get_cached_window(("slow",), 100, slow))
            await started.wait()
            await bot._get_cached_window(("older",), 100, fast)
            await bot._get_cached_window(("newer",), 100, fast)
            second = asyncio.create_task(bot._get_cached_window(("slow",), 100, slow))
            await asyncio.sleep(0)
            ready.set()
            self.assertEqual(await asyncio.gather(first, second), [[1], [1]])
            self.assertEqual(calls, ["slow"])
            self.assertEqual(len(bot.MESSAGE_WINDOW_CACHE), 1)

        with patch.multiple(bot, MESSAGE_WINDOW_CACHE={}, MESSAGE_WINDOW_CACHE_MAX_ENTRIES=1):
            asyncio.run(check())

    @given(st.lists(st.integers(-5, 25), max_size=100), st.integers(1, 110), st.integers(1, 15),
           st.sampled_from(["alltime", "weekly", "daily"]))
    @example([5, 5, 5], 2, 2, "alltime")
    def test_rank_and_leaderboard_agree_with_stable_sort(self, scores, uid, limit, mode):
        guild = Obj(id=1, get_member=lambda _: None)
        users = {str(i): {"xp": score, "weekly": {"points": score, "key": "2026-W01"},
                          "daily": {"xp": score, "day": "2025-12-31" if i % 2 else "2025-12-30"}}
                 for i, score in enumerate(scores, 1)}
        eligible = [i for i, score in enumerate(scores, 1) if score > 0 and (mode != "daily" or i % 2)]
        expected = sorted(eligible, key=lambda i: scores[i-1], reverse=True)
        with patch.multiple(bot, get_guild_engagement_state=lambda _: {"users": users},
                            _guild_now=lambda _: datetime(2025, 12, 31, tzinfo=timezone.utc)):
            top = bot.build_leaderboard_rows(guild, mode, limit=limit)
            self.assertEqual([row[0] for row in top], expected[:limit])
            position = expected.index(uid) + 1 if uid in expected else 0
            self.assertEqual(bot.get_user_rank_position(guild, uid, mode), (position, len(expected)))
