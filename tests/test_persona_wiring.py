import asyncio
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import bell_persona as bp  # noqa: E402

try:
    import bot  # noqa: E402
except Exception as error:  # pragma: no cover - environment without bot deps
    bot = None
    IMPORT_ERROR = error


@unittest.skipIf(bot is None, "bot module could not be imported")
class WiringTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        bot.ROAST_SETTINGS = bp.RoastSettings(Path(self.tmp.name) / "roast.json")
        self.calls = []
        self.replies = []
        self._orig = bot.request_ai_completion

        async def fake(messages, **kwargs):
            self.calls.append(messages)
            return self.replies.pop(0)

        bot.request_ai_completion = fake

    def tearDown(self):
        bot.request_ai_completion = self._orig
        self.tmp.cleanup()

    def run_reply(self, text="explain recursion", author=7, mentioned=()):
        return asyncio.run(
            bot.persona_chat_reply(
                guild_id=1, author_id=author, mentioned_ids=list(mentioned), history=[], user_text=text
            )
        )

    def system(self, index=0):
        return self.calls[index][0]["content"]

    def test_default_reply_uses_the_friendly_persona(self):
        self.replies = ["Recursion: a function that calls itself. You've got this!"]
        self.assertEqual(self.run_reply(), "Recursion: a function that calls itself. You've got this!")
        self.assertIn("motivating", self.system())
        self.assertNotIn("savage", self.system())

    def test_roast_level_uses_the_savage_persona(self):
        bot.ROAST_SETTINGS.set_level(1, "roast")
        self.replies = ["Recursion: see recursion. Anything else, genius?"]
        self.run_reply()
        self.assertIn("savage", self.system())

    def test_flagged_reply_gets_one_milder_retry(self):
        self.replies = ["you're so fat lol", "Recursion calls itself. Try reading the docs for once."]
        out = self.run_reply()
        self.assertEqual(out, "Recursion calls itself. Try reading the docs for once.")
        self.assertEqual(len(self.calls), 2)
        self.assertIn("mild", self.system(1))

    def test_twice_flagged_reply_is_never_sent(self):
        self.replies = ["kys", "your mom says hi"]
        self.assertEqual(self.run_reply(), bp.WITHHELD)

    def test_opted_out_author_gets_plain_prompt_and_no_filter_rewrite(self):
        bot.ROAST_SETTINGS.set_opt_out(1, 7, True)
        self.replies = ["Recursion is a function calling itself."]
        self.run_reply()
        self.assertNotIn("savage", self.system())
        self.assertEqual(len(self.calls), 1)

    def test_off_level_uses_plain_prompt(self):
        bot.ROAST_SETTINGS.set_level(1, "off")
        self.replies = ["Plain answer."]
        self.run_reply()
        self.assertNotIn("savage", self.system())

    def test_distress_message_gets_no_persona(self):
        self.replies = ["That sounds really hard. Please reach out to someone you trust."]
        self.run_reply(text="i want to die")
        self.assertNotIn("savage", self.system())

    def test_opted_out_mention_adds_protection_note(self):
        bot.ROAST_SETTINGS.set_opt_out(1, 99, True)
        self.replies = ["Ok."]
        self.run_reply(text="roast him", mentioned=[99])
        self.assertIn("opted out", self.system())

    def test_other_prompts_are_unchanged(self):
        self.assertNotIn("savage", bot.AI_SYSTEM_PROMPT)
        self.assertNotIn("savage", bot.PSYCH_SYSTEM_PROMPT)


if __name__ == "__main__":
    unittest.main()
