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

    def test_guess_with_gender_from_roles(self):
        out = self.render({"guess": "Member A", "confidence": 0.8, "chemistry": "teasing"})
        self.assertIn("opposite gender (by server roles)", out)
        self.assertIn("Ann", out)
        self.assertIn("playful guess", out)

    def test_unknown_gender_is_not_guessed(self):
        out = self.render({"guess": "Member A", "confidence": 0.8}, tg=None)
        self.assertIn("gender unknown", out)

    def test_low_confidence_or_invented_guess_gives_none(self):
        self.assertIn("no clear guess", self.render({"guess": "Member A", "confidence": 0.2}))
        self.assertIn("no clear guess", self.render({"guess": "Member Z", "confidence": 0.9}))

    def test_model_failure_still_shows_local_counts(self):
        out = self.render({})
        self.assertIn("Ann (5)", out)
        self.assertIn("no clear guess", out)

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
            self.assertEqual(set(p.read_text() and __import__("json").loads(p.read_text())), {"opt_out", "notice"})

    def test_corrupt_state_file(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "s.json"; p.write_text("{bad")
            self.assertFalse(cg.CrushState(p).notice_posted(1))


class WiringTests(unittest.TestCase):
    def test_bot_source_wires_commands(self):
        src = Path("bot.py").read_text(encoding="utf-8")
        for name in ('name="crush"', 'name="nocrush"', 'name="crushme"', 'name="crushguess"', "reasoning_effort"):
            self.assertIn(name, src)


if __name__ == "__main__":
    unittest.main()
