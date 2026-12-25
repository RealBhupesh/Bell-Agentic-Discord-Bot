"""Privacy, rate and display regressions in the /crush flow."""

import asyncio
import math
import tempfile
import unittest
from collections import Counter
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock, patch

from hypothesis import example, given, strategies as st

import bot
import crush_guess as cg


def transcript(n):
    return [cg.Msg(i, 1, 1 if i % 2 == 0 else 2, f"chat line {i}", i) for i in range(n)]


class CrushProperties(unittest.TestCase):
    @given(st.integers(1, 40), st.integers(0, 200), st.integers(0, 1000))
    def test_foreign_channel_and_excluded_lines_never_enter_excerpt(self, n, time, budget):
        rows = transcript(n)
        rows += [cg.Msg(1000, 2, 2, "other channel", time), cg.Msg(1001, 1, 3, "private", time),
                 cg.Msg(1002, 1, 4, "automated", time, is_bot=True)]
        counts, text, names, lines = cg.prepare_history(rows, 1, {3})
        self.assertEqual((counts, text, names, lines), cg.prepare_history(transcript(n), 1, set()))
        clipped, labels, length = cg.build_history_file(rows, 1, {3}, counts, budget)
        self.assertLessEqual(len(clipped), budget)
        self.assertTrue(text.endswith(clipped))
        self.assertEqual(length, len(clipped.splitlines()))
        self.assertFalse({3, 4} & labels.keys())

    @given(st.integers(0, 300), st.booleans(), st.booleans(), st.booleans())
    @example(180, True, True, False)
    def test_interaction_weights_and_eligibility(self, gap, same_channel, reply, exclude):
        messages = [cg.Msg(1, 1, 1, "hi", 0, reply_to_author_id=2 if reply else None, mention_ids=(1, 2)),
                    cg.Msg(2, 1 if same_channel else 2, 2, "hello", gap)]
        counts = cg.count_interactions(messages, 1, {2} if exclude else set())
        self.assertEqual(counts, {} if exclude else {2: 1 + 3 * reply + int(same_channel and gap <= 180)})
        self.assertFalse(cg.count_interactions(messages, 1, {1}))

    @given(st.one_of(st.floats(), st.text(), st.none(), st.booleans(), st.integers()))
    @example(math.inf)
    @example(10**500)
    @example("80%")
    @example(80)
    def test_confidence_is_bounded(self, value):
        score = cg._confidence(value)
        self.assertTrue(0 <= score <= 1)
        if value in (80, "80%"):
            self.assertEqual(score, 0.8)

    @given(st.integers(1, 100), st.sampled_from(["Member A", "Member D", "none", "", "Target"]))
    @example(80, "Member A")
    def test_guess_uses_local_top_three_and_readable_names(self, percent, label):
        rendered = cg.render_result(
            target_name="Alice", counts=Counter({1: 5, 2: 4, 3: 3, 4: 2}), names=cg.pseudonyms([1, 2, 3, 4]),
            display={1: "Bob"}, target_gender=None, gender_of=lambda _: None, lines_used=30,
            model_json={"chemistry": "Target and Member A chat", "guess": label, "confidence": f"{percent}%"},
        )
        self.assertIn("Alice and Bob chat", rendered)
        self.assertNotIn("Member A", rendered)
        self.assertIn(f"{percent}% sure" if percent >= 45 and label == "Member A" else "no clear guess", rendered)

    @given(st.integers(10**15, 10**22))
    def test_raw_ids_contacts_and_links_are_removed(self, uid):
        redacted = cg.clean_text(f"<@!{uid}> <#{uid}> abc{uid} https://e.org/{uid} me@ex.com +1-555-123-4567")
        self.assertEqual(redacted, "@someone abc")

    @given(st.lists(st.tuples(st.integers(1, 3), st.integers(1, 6), st.integers(0, 20)), max_size=70))
    def test_rate_gate_agrees_with_event_log(self, events):
        now = 0
        gate = cg.RateGate(daily_cap=3, cooldown=10, now=lambda: now, today=lambda: str(now // 100))
        accepted = []
        for guild, uid, elapsed in events:
            now += elapsed
            too_soon = any(g == guild and u == uid and now - t < 10 for g, u, t in accepted)
            over_cap = sum(g == guild and t // 100 == now // 100 for g, u, t in accepted) >= 3
            self.assertEqual(bool(gate.check(guild, uid)), too_soon or over_cap)
            if not too_soon and not over_cap:
                gate.record(guild, uid)
                accepted.append((guild, uid, now))


class CrushWiring(unittest.TestCase):
    @given(st.integers(0, 9), st.sampled_from(["ok", "disable", "exclude", "during_model"]))
    @example(4, "ok")
    @example(5, "ok")
    @example(8, "during_model")
    def test_quota_only_for_ready_requests_and_recheck_after_await(self, n, change):
        gate = cg.RateGate(daily_cap=1)
        member = Obj(id=1, display_name="Alice", bot=False, roles=[])
        ctx = Obj(author=Obj(id=3), guild=Obj(id=1, get_member=lambda _: None), typing=nullcontext, send=AsyncMock())
        member.guild = ctx.guild

        async def scan(*args):
            await asyncio.sleep(0)
            if change == "exclude":
                state.set_opt_out(1, 1, True)
            if change == "disable":
                state.mark_notice_posted(1, False)
            return transcript(n)

        async def model(*args, **kwargs):
            if change == "during_model":
                state.set_opt_out(1, 2, True)
            return "{}"

        async def run():
            await asyncio.gather(*(bot.crush_command.callback(ctx, member) for _ in range(2)))

        with tempfile.TemporaryDirectory() as directory:
            state = cg.CrushState(Path(directory) / "state.json")
            state.mark_notice_posted(1)
            provider = AsyncMock(side_effect=model)
            with patch.multiple(bot, crush_state=state, crush_gate=gate, collect_crush_messages=scan,
                                request_groq_completion=provider):
                asyncio.run(run())
        used = change in {"ok", "during_model"} and n >= 5
        self.assertEqual(provider.await_count, int(used))
        self.assertEqual(bool(gate.check(1, 4)), used)
        published = [call for call in ctx.send.await_args_list if "Crush guess for" in call.args[0]]
        self.assertEqual(len(published), int(used and change == "ok"))

    @given(st.lists(st.sampled_from(["on", "off", "status"]), max_size=12))
    @example(["off", "on", "off", "status", "on"])
    def test_disabling_survives_restart_and_notice_is_posted_once(self, actions):
        ctx = Obj(guild=Obj(id=4), channel=Obj(send=AsyncMock()), send=AsyncMock())
        enabled = False
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            for action in actions:
                with patch.object(bot, "crush_state", cg.CrushState(path)):
                    asyncio.run(bot.crushguess_admin.callback(ctx, action))
                if action != "status":
                    enabled = action == "on"
                self.assertEqual(cg.CrushState(path).notice_posted(4), enabled)
        self.assertEqual(ctx.channel.send.await_count, int("on" in actions))

    def test_excluded_content_is_never_accessed(self):
        class Hidden:
            author = Obj(id=2, bot=False)

            @property
            def content(self):
                raise AssertionError("Read private content")

        async def history(limit):
            yield Hidden()

        with tempfile.TemporaryDirectory() as directory:
            state = cg.CrushState(Path(directory) / "settings.json")
            state.mark_notice_posted(1)
            state.set_opt_out(1, 2, True)
            with patch.multiple(bot, crush_state=state, get_readable_text_channels=lambda _: [Obj(history=history)]):
                self.assertFalse(asyncio.run(bot.collect_crush_messages(Obj(id=1), 1)))
