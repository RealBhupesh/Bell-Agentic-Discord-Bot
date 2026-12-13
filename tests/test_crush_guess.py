import tempfile
import unittest
from collections import Counter
from pathlib import Path

import crush_guess as cg

T = 100


def m(i, author, text, t, reply=None, mentions=(), bot=False, ch=1):
    return cg.Msg(i, ch, author, text, float(t), reply, tuple(mentions), bot)


class CleanTests(unittest.TestCase):
    def test_strips_links_contacts_and_ids(self):
        out = cg.clean_text("hi <@5> see https://x.com/a mail a@b.com call +1 555 123 4567 <#99>", {5: "Member A"})
        self.assertIn("@Member A", out)
        for bad in ("http", "a@b.com", "555", "<#"):
            self.assertNotIn(bad, out)

    def test_unknown_mention_becomes_someone(self):
        self.assertIn("@someone", cg.clean_text("yo <@!77>"))


class CountTests(unittest.TestCase):
    def test_reply_and_adjacent_counts(self):
        msgs = [m(1, 1, "hello", 0), m(2, T, "hey", 10), m(3, T, "reply", 20, reply=1), m(4, 2, "lol", 400)]
        c = cg.count_interactions(msgs, T, set())
        self.assertGreater(c[1], c[2] if 2 in c else 0)
        self.assertNotIn(T, c)

    def test_bots_and_opted_out_never_counted(self):
        msgs = [m(1, 1, "a", 0, bot=True), m(2, T, "b", 5, reply=1), m(3, 2, "c", 6), m(4, T, "d", 7, mentions=(2,))]
        c = cg.count_interactions(msgs, T, {2})
        self.assertNotIn(1, c)
        self.assertNotIn(2, c)

    def test_other_replying_to_target_counts(self):
        c = cg.count_interactions([m(1, T, "x", 0), m(2, 3, "y", 9000, reply=None, mentions=(T,))], T, set())
        self.assertEqual(c[3], 1)


class HistoryTests(unittest.TestCase):
    def setUp(self):
        self.msgs = [m(i, T if i % 2 else 7, f"line number {i} https://x.io", i * 10) for i in range(1, 41)]
        self.counts = cg.count_interactions(self.msgs, T, set())

    def test_pseudonyms_no_ids_or_links(self):
        text, names, n = cg.build_history_file(self.msgs, T, set(), self.counts, 10000)
        self.assertGreater(n, 0)
        self.assertIn("Target:", text)
        self.assertIn("Member A:", text)
        self.assertNotIn("http", text)
        self.assertNotIn("100", text.split("line number")[0])

    def test_budget_trims_keeping_newest(self):
        text, _, n = cg.build_history_file(self.msgs, T, set(), self.counts, 200)
        self.assertLessEqual(len(text), 200)
        self.assertIn("line number 40", text)
        self.assertNotIn("line number 1 ", text)

    def test_opted_out_text_never_included(self):
        msgs = self.msgs + [m(99, 8, "secret opted out words", 205)]
        counts = cg.count_interactions(msgs, T, {8})
        text, _, _ = cg.build_history_file(msgs, T, {8}, counts, 10000)
        self.assertNotIn("secret", text)

    def test_budget_within_free_tier(self):
        tokens = (cg.history_char_budget() + len(cg.SYSTEM_PROMPT)) / cg.CHARS_PER_TOKEN
        self.assertLess(tokens + cg.OUTPUT_TOKEN_CAP, 8000)


class ParseRenderTests(unittest.TestCase):
    def test_parse_fenced_and_garbage(self):
        self.assertEqual(cg.parse_model_json('```json\n{"guess":"Member A"}\n```')["guess"], "Member A")
        self.assertEqual(cg.parse_model_json("nope"), {})
        self.assertEqual(cg.parse_model_json("[1]"), {})

    def render(self, mj, tg="male", pg="female"):
        counts = Counter({1: 5, 2: 2})
        return cg.render_result(
            target_name="Sam", counts=counts, names={1: "Member A", 2: "Member B"},
            display={1: "Ann", 2: "Bo"}, model_json=mj, target_gender=tg,
            gender_of=lambda u: pg, lines_used=30,
        )

    def test_guess_with_opposite_gender(self):
        out = self.render({"guess": "Member A", "confidence": 0.8, "chemistry": "teasing"})
        self.assertIn("opposite gender", out)
        self.assertIn("crush score", out)
        self.assertIn("Ann", out)
        self.assertIn("playful guess", out)

    def test_unknown_gender_says_how_to_set_it(self):
        out = self.render({"guess": "Member A", "confidence": 0.8}, tg=None)
        self.assertIn("/setgender", out)

    def test_low_confidence_or_invented_guess_falls_back_to_top_chat_partner(self):
        for mj in ({"guess": "Member B", "confidence": 0.2}, {"guess": "Member Z", "confidence": 0.9}):
            r = cg.build_result(
                target_name="Sam", counts=Counter({1: 5, 2: 2}), names={1: "Member A", 2: "Member B"},
                display={1: "Ann", 2: "Bo"}, model_json=mj, target_gender="male",
                gender_of=lambda u: "female", lines_used=30,
            )
            self.assertEqual(r.guess_name, "Ann")
            self.assertEqual(r.guess_source, "chats")

    def test_confident_model_can_pick_another_top_candidate(self):
        r = cg.build_result(
            target_name="Sam", counts=Counter({1: 5, 2: 4}), names={1: "Member A", 2: "Member B"},
            display={1: "Ann", 2: "Bo"}, model_json={"guess": "Member B", "confidence": 0.9},
            target_gender=None, gender_of=lambda u: None, lines_used=30,
        )
        self.assertEqual((r.guess_name, r.guess_source), ("Bo", "ai"))

    def test_model_failure_still_names_a_crush(self):
        out = self.render({})
        self.assertIn("Ann (", out)
        self.assertIn("Crush: **Ann**", out)

    def test_no_partners(self):
        out = cg.render_result(target_name="S", counts=Counter(), names={}, display={}, model_json={},
                               target_gender=None, gender_of=lambda u: None, lines_used=0)
        self.assertIn("Nothing to go on", out)


class GateStateTests(unittest.TestCase):
    def test_cooldown_and_daily_cap(self):
        t = [0.0]
        g = cg.RateGate(daily_cap=2, cooldown=60, now=lambda: t[0], today=lambda: "d1")
        self.assertIsNone(g.check(1, 1)); g.record(1, 1)
        self.assertIn("Slow down", g.check(1, 1))
        t[0] = 100
        self.assertIsNone(g.check(1, 2)); g.record(1, 2)
        self.assertIn("budget", g.check(1, 3))

    def test_state_roundtrip_and_no_content(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "s.json"
            s = cg.CrushState(p)
            self.assertFalse(s.opted_out(1, 5))
            self.assertTrue(s.set_opt_out(1, 5, True))
            self.assertTrue(s.mark_notice_posted(1))
            s2 = cg.CrushState(p)
            self.assertTrue(s2.opted_out(1, 5))
            self.assertTrue(s2.notice_posted(1))
            s2.set_opt_out(1, 5, False)
            self.assertFalse(cg.CrushState(p).opted_out(1, 5))
            self.assertEqual(set(__import__("json").loads(p.read_text())), {"opt_out", "notice"})

    def test_corrupt_state_file(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "s.json"; p.write_text("{bad")
            self.assertFalse(cg.CrushState(p).notice_posted(1))


DAY = 86400.0


class BondTests(unittest.TestCase):
    def test_mutual_beats_louder_one_sided(self):
        msgs = []
        i = 0
        # Member 1 floods the target with mentions; the target never answers.
        for k in range(6):
            i += 1; msgs.append(m(i, 1, "hey", k * 1000, mentions=(T,)))
        # Target and member 2 reply to each other.
        for k in range(2):
            i += 1; msgs.append(m(i, T, "hi", 50000 + k * 1000, reply=2))
            i += 1; msgs.append(m(i, 2, "hello", 50000 + k * 1000 + 500, reply=T))
        bonds = cg.analyze_bonds(msgs, T, set())
        self.assertEqual(bonds[2].direction(), "mutual")
        self.assertEqual(bonds[1].direction(), "incoming")
        self.assertGreater(bonds[1].incoming + bonds[1].outgoing, 0)
        ranked = cg.rank_bonds(bonds)
        self.assertEqual(ranked.most_common(1)[0][0], 2)

    def test_recent_chats_weigh_more(self):
        old = [m(1, T, "a", 0, reply=1), m(2, 1, "b", 10, reply=T)]
        new = [m(3, T, "c", 60 * DAY, reply=2), m(4, 2, "d", 60 * DAY + 10, reply=T)]
        bonds = cg.analyze_bonds(old + new, T, set(), now=60 * DAY)
        self.assertGreater(bonds[2].score, bonds[1].score * 4)
        self.assertAlmostEqual(cg.recency_weight(0, 14 * DAY), 0.5)
        self.assertEqual(cg.recency_weight(0, 10000 * DAY), 0.05)

    def test_turns_and_quick_replies_only_within_a_channel(self):
        # Same timestamps, different channels: not a conversation.
        msgs = [m(1, T, "a", 0, ch=1), m(2, 5, "b", 5, ch=2)]
        self.assertEqual(cg.analyze_bonds(msgs, T, set()), {})
        msgs = [m(1, T, "a", 0, ch=1), m(2, 5, "b", 5, ch=1)]
        bonds = cg.analyze_bonds(msgs, T, set())
        self.assertEqual(bonds[5].quick_replies, 1)
        self.assertEqual(bonds[5].direction(), "nearby")

    def test_bots_and_opted_out_never_bonded(self):
        msgs = [m(1, 1, "a", 0, bot=True, reply=T), m(2, T, "b", 5, reply=1),
                m(3, 2, "c", 6, reply=T), m(4, T, "d", 7, mentions=(2,))]
        bonds = cg.analyze_bonds(msgs, T, {2})
        self.assertNotIn(1, bonds)
        self.assertNotIn(2, bonds)

    def test_history_neighbours_stay_in_their_channel(self):
        # Member 9 posts in another channel right next to the target's message.
        msgs = [m(1, T, "hello there", 100, ch=1), m(2, 5, "hey you", 110, ch=1),
                m(3, 9, "unrelated chatter", 105, ch=2)]
        counts = Counter({5: 3, 9: 1})
        text, _, _ = cg.build_history_file(msgs, T, set(), counts, 10000)
        self.assertIn("hey you", text)
        self.assertNotIn("unrelated", text)

    def test_meter(self):
        self.assertEqual(cg.meter(1.0), "\u2588" * 10)
        self.assertEqual(cg.meter(0.0), "\u2591" * 10)
        self.assertEqual(cg.meter(0.5, width=4), "\u2588\u2588\u2591\u2591")
        self.assertEqual(cg.meter(7.0, width=3), "\u2588" * 3)


class ResultTests(unittest.TestCase):
    def build(self, mj):
        counts = Counter({1: 8, 2: 4})
        bonds = {1: cg.Bond(outgoing=3, incoming=3), 2: cg.Bond(incoming=4)}
        return cg.build_result(
            target_name="Sam", counts=counts, names={1: "Member A", 2: "Member B"},
            display={1: "Ann", 2: "Bo"}, model_json=mj, target_gender="male",
            gender_of=lambda u: "female", lines_used=30, bonds=bonds,
        )

    def test_partners_carry_score_meter_and_direction(self):
        r = self.build({})
        self.assertEqual(r.partners[0], ("Ann", cg.crush_score(1.0, 1.0), 1.0, "mutual"))
        self.assertEqual(r.partners[1][2], 0.5)
        self.assertEqual(r.partners[1][3], "they reach out to Sam more")
        self.assertGreater(r.partners[0][1], r.partners[1][1])
        self.assertEqual(r.guess_name, "Ann")

    def test_crush_score_bounds(self):
        self.assertEqual(cg.crush_score(0, 0, 0), 1)
        self.assertEqual(cg.crush_score(1, 1, 1), 99)
        self.assertEqual(cg.crush_score(1.0, 1.0, 0.0), 85)

    def test_confidence_given_as_percent_is_clamped(self):
        self.assertAlmostEqual(cg.parse_confidence(80), 0.8)
        self.assertAlmostEqual(cg.parse_confidence("65%"), 0.65)
        self.assertAlmostEqual(cg.parse_confidence("0.7"), 0.7)
        self.assertEqual(cg.parse_confidence(5000), 1.0)
        self.assertEqual(cg.parse_confidence(-3), 0.0)
        self.assertEqual(cg.parse_confidence(None), 0.0)
        r = self.build({"guess": "member a", "confidence": 90})
        self.assertEqual(r.guess_name, "Ann")
        self.assertEqual(r.guess_source, "ai")
        self.assertIn("crush score", r.text())

    def test_model_pseudonyms_are_shown_as_names(self):
        r = self.build({"chemistry": "Target and Member A banter; Member B lurks", "vibe_tags": ["Member A fan"],
                        "guess": "Member A", "confidence": 0.9})
        self.assertEqual(r.chemistry, "Sam and Ann banter; Bo lurks")
        self.assertEqual(r.vibe_tags, ["Ann fan"])
        self.assertEqual(cg.unmask("Member AB", {1: "Member A"}, {1: "Ann"}, "Sam"), "Member AB")

    def test_prompt_includes_bond_stats_without_ids(self):
        bonds = {12345: cg.Bond(outgoing=3, incoming=1.5, turns=2, quick_replies=1)}
        msgs = cg.build_messages("Target: hi", Counter({12345: 4}), {12345: "Member A", T: "Target"}, bonds)
        user = msgs[1]["content"]
        self.assertIn("Member A: target reaches out 3.0, reaches back 1.5", user)
        self.assertNotIn("12345", user)


class GateCacheStateTests(unittest.TestCase):
    def test_refund_returns_daily_slot_but_keeps_cooldown(self):
        t = [0.0]
        g = cg.RateGate(daily_cap=1, cooldown=60, now=lambda: t[0], today=lambda: "d1")
        g.record(1, 1)
        g.refund(1)
        self.assertIn("Slow down", g.check(1, 1))
        self.assertIsNone(g.check(1, 2))
        g.refund(1); g.refund(1)  # never goes negative
        g.record(1, 2)
        self.assertIn("budget", g.check(1, 3))

    def test_result_cache_expires_and_clears_per_guild(self):
        t = [0.0]
        c = cg.ResultCache(ttl=100, now=lambda: t[0])
        r = cg.CrushResult(target_name="Sam", lines_used=10, partners=[])
        c.put(1, 5, r); c.put(2, 5, r)
        self.assertIs(c.get(1, 5), r)
        c.clear_guild(1)
        self.assertIsNone(c.get(1, 5))
        self.assertIs(c.get(2, 5), r)
        t[0] = 101
        self.assertIsNone(c.get(2, 5))

    def test_on_by_default_and_off_survives_restart(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "s.json"
            s = cg.CrushState(p)
            self.assertTrue(s.enabled(1))
            self.assertFalse(s.notice_posted(1))
            s.mark_notice_posted(1)
            self.assertTrue(s.enabled(1))
            s.set_enabled(1, False)
            self.assertFalse(cg.CrushState(p).enabled(1))
            self.assertTrue(cg.CrushState(p).notice_posted(1))
            s.set_enabled(1, True)
            self.assertTrue(cg.CrushState(p).enabled(1))
            self.assertNotIn("disabled", __import__("json").loads(p.read_text()))


class GenderTests(unittest.TestCase):
    GENDERS = {1: "female", 2: "male", 3: None, 4: "female"}

    def test_same_gender_partners_are_dropped_unknown_kept(self):
        counts = Counter({1: 9, 2: 5, 3: 4, 4: 3})
        kept, note = cg.apply_gender_preference(counts, "female", self.GENDERS.get)
        self.assertEqual(set(kept), {2, 3})
        self.assertEqual(note, "")

    def test_unknown_target_gender_keeps_everyone(self):
        counts = Counter({1: 9, 2: 5})
        self.assertEqual(cg.apply_gender_preference(counts, None, self.GENDERS.get), (counts, ""))

    def test_nobody_left_keeps_everyone_with_a_note(self):
        counts = Counter({1: 9, 4: 3})
        kept, note = cg.apply_gender_preference(counts, "female", self.GENDERS.get)
        self.assertEqual(kept, counts)
        self.assertIn("No opposite-gender match", note)

    def test_self_gender_parsing(self):
        for text, want in (("bell I'm a girl", "female"), ("i am male", "male"), ("Im a guy lol", "male"),
                           ("bell i am a woman", "female"), ("I'm a gamer", None), ("girl power", None)):
            self.assertEqual(cg.parse_self_gender(text), want, text)
        self.assertEqual(cg.parse_gender_word("Boy"), "male")
        self.assertIsNone(cg.parse_gender_word("other"))

    def test_self_set_gender_roundtrip(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "s.json"
            s = cg.CrushState(p)
            self.assertIsNone(s.gender(1, 5))
            s.set_gender(1, 5, "female")
            self.assertEqual(cg.CrushState(p).gender(1, 5), "female")
            self.assertIsNone(cg.CrushState(p).gender(2, 5))
            s.set_gender(1, 5, None)
            self.assertIsNone(cg.CrushState(p).gender(1, 5))
            self.assertNotIn("gender", __import__("json").loads(p.read_text()))


class WiringTests(unittest.TestCase):
    def test_bot_source_wires_commands(self):
        src = Path("bot.py").read_text(encoding="utf-8")
        for name in ('name="crush"', 'name="nocrush"', 'name="crushme"', 'name="crushguess"', "reasoning_effort"):
            self.assertIn(name, src)


if __name__ == "__main__":
    unittest.main()
