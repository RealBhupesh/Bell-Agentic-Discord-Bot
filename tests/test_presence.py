import tempfile
import unittest
from pathlib import Path

import presence as pr

BOT = 999


def line(uid, text, t, **kw):
    return pr.ChatLine(uid, f"u{uid}", text, float(t), **kw)


class FilterTests(unittest.TestCase):
    def test_worth_considering(self):
        self.assertTrue(pr.worth_considering("anyone watching the match tonight later?"))
        self.assertFalse(pr.worth_considering("lol"))
        self.assertFalse(pr.worth_considering("https://example.com/a-very-long-link-with-no-words"))
        self.assertFalse(pr.worth_considering("my dad passed away last week and I feel awful"))
        self.assertFalse(pr.worth_considering("I want to kill myself honestly right now"))

    def test_directed_exchange(self):
        self.assertTrue(pr.is_directed_exchange([line(1, "a", 0, mention_ids=(2,))], BOT))
        self.assertTrue(pr.is_directed_exchange([line(1, "a", 0, reply_to_author_id=2)], BOT))
        self.assertFalse(pr.is_directed_exchange([line(1, "a", 0, mention_ids=(BOT,))], BOT))
        ping_pong = [line(1, "a", 0), line(2, "b", 10), line(1, "c", 20)]
        self.assertTrue(pr.is_directed_exchange(ping_pong, BOT))
        self.assertFalse(pr.is_directed_exchange([line(1, "a", 0), line(2, "b", 100), line(3, "c", 200)], BOT))
        self.assertFalse(pr.is_directed_exchange([], BOT))


class DecisionTests(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(pr.parse_decision('{"reply": true, "text": "nice"}'), (True, "nice"))
        self.assertEqual(pr.parse_decision('```json\n{"reply": true, "text": " hi  there "}\n```'), (True, "hi there"))
        self.assertEqual(pr.parse_decision('{"reply": false, "text": "x"}'), (False, ""))
        self.assertEqual(pr.parse_decision('{"reply": true, "text": ""}'), (False, ""))
        self.assertEqual(pr.parse_decision("sure!"), (False, ""))
        self.assertEqual(pr.parse_decision('{"reply": "yes", "text": "x"}'), (False, ""))

    def test_reply_length_capped(self):
        ok, text = pr.parse_decision('{"reply": true, "text": "%s"}' % ("a" * 2000))
        self.assertTrue(ok)
        self.assertLessEqual(len(text), pr.REPLY_MAX_CHARS)

    def test_vet_blocks_mass_mentions_and_unsafe(self):
        self.assertIsNone(pr.vet_reply("hey @everyone look"))
        self.assertIsNone(pr.vet_reply("i hope you die"))
        self.assertEqual(pr.vet_reply("fair point"), "fair point")

    def test_level_is_capped(self):
        self.assertEqual(pr.effective_level("roast", "light"), "light")
        self.assertEqual(pr.effective_level("off", "light"), "off")
        self.assertEqual(pr.effective_level("light", "roast"), "light")
        self.assertEqual(pr.effective_level("roast", "garbage"), "light")

    def test_messages_hide_urls_and_mentions(self):
        msgs = pr.build_messages([line(1, "see https://x.io <@5> great", 0)], "SYS")
        text = msgs[1]["content"]
        self.assertNotIn("http", text)
        self.assertNotIn("<@", text)
        self.assertEqual(msgs[0]["content"], "SYS")


class GateTests(unittest.TestCase):
    def gate(self, **kw):
        self.t = [1000.0]
        return pr.PresenceGate(now=lambda: self.t[0], today=lambda: "d", rng=lambda: 0.0, **kw)

    def test_quiet_after_bot_speaks(self):
        g = self.gate()
        g.record(1, 10)
        self.t[0] += 10000
        self.assertEqual(g.allowed(1, 10), "recently spoke")
        for _ in range(pr.QUIET_AFTER_BOT_MESSAGES):
            g.note_human_message(10)
        self.assertIsNone(g.allowed(1, 10))

    def test_cooldown_and_hourly_and_daily_caps(self):
        g = self.gate(cooldown=100, hourly_cap=2, daily_cap=3)
        g.record(1, 10)
        for _ in range(5):
            g.note_human_message(10)
        self.t[0] += 50
        self.assertEqual(g.allowed(1, 10), "cooldown")
        self.t[0] += 100
        g.record(1, 10)
        for _ in range(5):
            g.note_human_message(10)
        self.t[0] += 200
        self.assertEqual(g.allowed(1, 10), "hourly cap")
        self.t[0] += 4000  # hour passes
        g.record(1, 11)
        for _ in range(5):
            g.note_human_message(10)
        self.assertEqual(g.allowed(1, 10), "daily cap")

    def test_check_interval_limits_model_calls(self):
        g = self.gate()
        self.assertIsNone(g.allowed(1, 10))
        g.record_check(10)
        self.t[0] += 5
        self.assertEqual(g.allowed(1, 10), "checked recently")
        self.t[0] += pr.CHECK_INTERVAL_SECONDS
        self.assertIsNone(g.allowed(1, 10))

    def test_roll_uses_chance(self):
        g = pr.PresenceGate(chance=0.3, rng=lambda: 0.31)
        self.assertFalse(g.roll())
        g = pr.PresenceGate(chance=0.3, rng=lambda: 0.29)
        self.assertTrue(g.roll())


class StateTests(unittest.TestCase):
    def test_roundtrip_and_defaults_off(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "s.json"
            s = pr.PresenceState(p)
            self.assertFalse(s.channel_enabled(1, 2))
            self.assertTrue(s.set_channel(1, 2, True))
            self.assertTrue(s.set_opt_out(1, 7, True))
            s2 = pr.PresenceState(p)
            self.assertTrue(s2.channel_enabled(1, 2))
            self.assertFalse(s2.channel_enabled(1, 3))
            self.assertTrue(s2.opted_out(1, 7))
            s2.set_channel(1, 2, False)
            self.assertFalse(pr.PresenceState(p).channel_enabled(1, 2))

    def test_corrupt_file(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "s.json"
            p.write_text("{nope")
            self.assertEqual(pr.PresenceState(p).channels(1), [])

    def test_no_chat_content_in_state(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "s.json"
            s = pr.PresenceState(p)
            s.set_channel(1, 2, True)
            self.assertEqual(set(__import__("json").loads(p.read_text())), {"channels", "opt_out"})


if __name__ == "__main__":
    unittest.main()
