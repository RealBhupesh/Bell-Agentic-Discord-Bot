import json
import tempfile
import unittest
from datetime import date
from pathlib import Path

import bell_birthdays as bd
import bell_memory as bm
import bell_verdict as bv


class MemoryTests(unittest.TestCase):
    def store(self):
        d = tempfile.mkdtemp()
        return bm.MemoryStore(Path(d) / "m.json"), Path(d) / "m.json"

    def test_add_list_forget_roundtrip(self):
        s, p = self.store()
        self.assertTrue(s.add(1, 2, "I support Mumbai Indians")[0])
        self.assertTrue(s.add(1, 2, "i support mumbai indians")[0])  # duplicate
        self.assertEqual(len(s.notes(1, 2)), 1)
        self.assertEqual(bm.MemoryStore(p).notes(1, 2), ["I support Mumbai Indians"])
        self.assertEqual(s.notes(1, 3), [])
        self.assertTrue(s.forget_one(1, 2, 1))
        self.assertFalse(s.forget_one(1, 2, 1))
        s.add(1, 2, "likes chess")
        self.assertEqual(s.forget_all(1, 2), 1)
        self.assertEqual(s.prompt_block(1, 2), "")

    def test_rejects_secrets_and_empty(self):
        s, _ = self.store()
        for bad in ("my password is hunter2", "call me on 9876543210", "mail me a@b.com", "ok", "   "):
            self.assertFalse(s.add(1, 2, bad)[0], bad)
        self.assertEqual(s.notes(1, 2), [])

    def test_sanitizes_links_and_mentions(self):
        s, _ = self.store()
        s.add(1, 2, "I like https://x.io and <@5> @everyone chess")
        note = s.notes(1, 2)[0]
        for bad in ("http", "<@", "@everyone"):
            self.assertNotIn(bad, note)

    def test_cap_and_length(self):
        s, _ = self.store()
        for i in range(bm.MAX_NOTES):
            self.assertTrue(s.add(1, 2, f"fact number {i} about me")[0])
        self.assertFalse(s.add(1, 2, "one more fact please")[0])
        s2, _ = self.store()
        s2.add(1, 2, "x" * 1000)
        self.assertLessEqual(len(s2.notes(1, 2)[0]), bm.MAX_NOTE_CHARS)

    def test_prompt_block_only_for_that_person(self):
        s, _ = self.store()
        s.add(1, 2, "is vegetarian")
        self.assertIn("vegetarian", s.prompt_block(1, 2))
        self.assertEqual(s.prompt_block(1, 3), "")
        self.assertEqual(s.prompt_block(9, 2), "")

    def test_corrupt_file(self):
        d = tempfile.mkdtemp()
        p = Path(d) / "m.json"
        p.write_text("{bad")
        self.assertEqual(bm.MemoryStore(p).notes(1, 2), [])
        p.write_text(json.dumps({"notes": "oops"}))
        self.assertEqual(bm.MemoryStore(p).notes(1, 2), [])


class BirthdayTests(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(bd.parse_day_month("14 mar"), (14, 3))
        self.assertEqual(bd.parse_day_month("March 14th"), (14, 3))
        self.assertEqual(bd.parse_day_month("14/03"), (14, 3))
        self.assertEqual(bd.parse_day_month("29 feb"), (29, 2))
        self.assertEqual(bd.parse_day_month("sept 5"), (5, 9))
        for bad in ("31 feb", "0/3", "13/13", "tomorrow", "", "5 foo"):
            self.assertIsNone(bd.parse_day_month(bad), bad)

    def test_leap_day(self):
        self.assertTrue(bd.celebrates_on(29, 2, date(2027, 2, 28)))
        self.assertFalse(bd.celebrates_on(29, 2, date(2027, 3, 1)))
        self.assertTrue(bd.celebrates_on(29, 2, date(2028, 2, 29)))
        self.assertFalse(bd.celebrates_on(29, 2, date(2028, 2, 28)))

    def store(self):
        d = tempfile.mkdtemp()
        return bd.BirthdayStore(Path(d) / "b.json"), Path(d) / "b.json"

    def test_due_once_per_year_per_guild(self):
        s, p = self.store()
        s.set_birthday(1, 10, 3, 12)
        s.set_birthday(2, 11, 3, 12)
        today = date(2026, 12, 3)
        self.assertEqual(s.due(1, today), [10])
        s.mark_announced(1, 10, 2026)
        self.assertEqual(bd.BirthdayStore(p).due(1, today), [])
        self.assertEqual(s.due(1, date(2027, 12, 3)), [10])
        self.assertEqual(s.due(2, today), [11])

    def test_clear_and_channel(self):
        s, _ = self.store()
        s.set_birthday(1, 10, 3, 12)
        self.assertTrue(s.clear(1, 10))
        self.assertFalse(s.clear(1, 10))
        self.assertIsNone(s.channel(1))
        s.set_channel(1, 55)
        self.assertEqual(s.channel(1), 55)
        s.set_channel(1, None)
        self.assertIsNone(s.channel(1))

    def test_upcoming_wraps_year(self):
        s, _ = self.store()
        s.set_birthday(1, 10, 5, 1)
        s.set_birthday(1, 11, 20, 12)
        self.assertEqual([u for u, _, _ in s.upcoming(1, date(2026, 12, 3))], [11, 10])

    def test_wish_mentions_user(self):
        self.assertIn("<@42>", bd.wish_for(42, 0))
        self.assertIn("<@42>", bd.wish_for(42, 99))


class VerdictTests(unittest.TestCase):
    def test_messages_scrub_and_cap(self):
        lines = [bv.Line(f"u{i}", f"msg {i} https://x.io <@5>") for i in range(100)]
        v = bv.build_messages(lines, "verdict", topic="pineapple pizza")
        self.assertIn("pineapple", v[1]["content"])
        self.assertNotIn("http", v[1]["content"])
        self.assertNotIn("<@", v[1]["content"])
        self.assertEqual(v[1]["content"].count("msg "), bv.VERDICT_LINES)
        r = bv.build_messages(lines, "recap")
        self.assertEqual(r[1]["content"].count("msg "), bv.RECAP_LINES)
        self.assertNotIn("Topic", r[1]["content"])

    def test_vet(self):
        self.assertIsNone(bv.vet(""))
        self.assertIsNone(bv.vet("ping @everyone now"))
        self.assertIsNone(bv.vet("i hope you die"))
        self.assertEqual(bv.vet("Team pizza wins."), "Team pizza wins.")


if __name__ == "__main__":
    unittest.main()
