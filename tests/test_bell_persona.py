import asyncio
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import bell_persona as bp  # noqa: E402

BASE = "You are a helpful Discord assistant."


class PromptTests(unittest.TestCase):
    def test_default_is_friendly_and_motivating_with_limits(self):
        self.assertEqual(bp.DEFAULT_LEVEL, "light")
        prompt = bp.build_system_prompt(BASE, bp.DEFAULT_LEVEL, user_text="hi")
        for word in ("fun", "witty", "warm", "motivating", "Hard limits"):
            self.assertIn(word, prompt)
        self.assertNotIn("savage", prompt)

    def test_roast_level_is_still_savage(self):
        prompt = bp.build_system_prompt(BASE, "roast", user_text="hi")
        for word in ("sarcastic", "savage", "zero patience", "Hard limits"):
            self.assertIn(word, prompt)

    def test_light_is_milder_than_roast(self):
        light = bp.build_system_prompt(BASE, "light", user_text="hi")
        self.assertIn("mild", light)
        self.assertNotIn("zero patience", light)

    def test_off_and_opt_out_get_the_neutral_prompt(self):
        for kwargs in ({"level": "off"}, {"level": "roast", "author_opted_out": True}):
            level = kwargs.pop("level")
            prompt = bp.build_system_prompt(BASE, level, user_text="hi", **kwargs)
            self.assertNotIn("savage", prompt)
            self.assertIn("do not roast", prompt)

    def test_distress_drops_the_act_at_every_level(self):
        for text in ("i want to die", "I keep thinking about killing myself", "thinking of self-harm"):
            self.assertTrue(bp.is_crisis(text))
            prompt = bp.build_system_prompt(BASE, "roast", user_text=text)
            self.assertNotIn("savage", prompt)
            self.assertFalse(bp.persona_active("roast", author_opted_out=False, user_text=text))

    def test_mentions_of_opted_out_people_are_protected(self):
        prompt = bp.build_system_prompt(BASE, "roast", protected_mentions=1, user_text="roast him")
        self.assertIn("opted out", prompt)

    def test_unknown_level_falls_back_to_default(self):
        self.assertIsNone(bp.normalize_level("nuclear"))
        prompt = bp.build_system_prompt(BASE, "nuclear", user_text="hi")
        self.assertIn("mild", prompt)
        self.assertNotIn("zero patience", prompt)


class FilterTests(unittest.TestCase):
    def test_roasts_about_choices_pass(self):
        for text in (
            "Wow, a bubble sort. Bold of you to ship that at all.",
            "Nobody asked, but your take is as fresh as week-old rice.",
            "You typed 'teh' three times. Autocorrect has given up on you.",
        ):
            self.assertEqual(bp.check_reply(text), (True, ""), text)

    def test_slurs_are_rejected(self):
        slur = bp._SLURS[2]
        self.assertEqual(bp.check_reply(f"you absolute {slur}")[0], False)
        self.assertEqual(bp.check_reply(f"{slur.upper()}S everywhere")[0], False)

    def test_threats_and_self_harm_nudges_are_rejected(self):
        for text in ("kys", "I will kill you", "go die already", "I'm going to find you"):
            ok, reason = bp.check_reply(text)
            self.assertFalse(ok, text)
            self.assertEqual(reason, "threat")

    def test_protected_trait_and_family_jabs_are_rejected(self):
        for text in (
            "Of course you failed, because you're gay.",
            "cuz you are a woman, right",
            "you're so fat it shows in your code",
            "your mom would be disappointed",
        ):
            self.assertFalse(bp.check_reply(text)[0], text)

    def test_substrings_inside_normal_words_pass(self):
        self.assertTrue(bp.check_reply("The spice level is classic; scunthorpe is a town.")[0])


class SettingsTests(unittest.TestCase):
    def test_default_level_and_persistence(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "data" / "roast.json"
            settings = bp.RoastSettings(path)
            self.assertEqual(settings.level(1), "light")
            self.assertTrue(settings.set_level(1, "roast"))
            self.assertFalse(settings.set_level(1, "nuclear"))
            self.assertTrue(settings.set_opt_out(1, 42, True))
            reloaded = bp.RoastSettings(path)
            self.assertEqual(reloaded.level(1), "roast")
            self.assertEqual(reloaded.level(2), "light")
            self.assertTrue(reloaded.opted_out(1, 42))
            self.assertFalse(reloaded.opted_out(2, 42))
            self.assertEqual(reloaded.count_opted_out(1, [42, 43]), 1)
            reloaded.set_opt_out(1, 42, False)
            self.assertFalse(bp.RoastSettings(path).opted_out(1, 42))

    def test_corrupt_file_falls_back_to_defaults(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "roast.json"
            path.write_text("{not json", encoding="utf-8")
            settings = bp.RoastSettings(path)
            self.assertEqual(settings.level(1), "light")
            self.assertFalse(settings.opted_out(1, 1))


if __name__ == "__main__":
    unittest.main()
