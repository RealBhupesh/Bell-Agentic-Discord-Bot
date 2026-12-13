import unittest

import bell_intents as bi


class ParseTests(unittest.TestCase):
    def check(self, text, name, target=None, arg=None):
        intent = bi.parse(text)
        self.assertIsNotNone(intent, text)
        self.assertEqual(intent.name, name, text)
        if target is not None:
            self.assertEqual(intent.target, target, text)
        if arg is not None:
            self.assertEqual(intent.arg, arg, text)

    def test_avatar_phrasings(self):
        self.check("show her avatar", "avatar", "reply")
        self.check("show her pfp", "avatar", "reply")
        self.check("show her photo", "avatar", "reply")
        self.check("show me her photo", "avatar", "reply")
        self.check("send his dp", "avatar", "reply")
        self.check("my avatar", "avatar", "self")
        self.check("show me avatar", "avatar", "self")
        self.check("show <@42>'s pfp", "avatar", "mention")
        self.check("show riya's photo", "avatar", "name:riya")
        self.check("show pfp of riya", "avatar", "name:riya")
        self.check("show your pfp", "avatar", "bot")

    def test_avatar_not_triggered_by_chat(self):
        for text in ("what is a photo", "i love this photo", "nice pic", "how are you"):
            self.assertIsNone(bi.parse(text), text)

    def test_crush_phrasings(self):
        self.check("who is my crush", "crush", "self")
        self.check("find my crush", "crush", "self")
        self.check("crush", "crush", "self")
        self.check("crush her", "crush", "reply")
        self.check("who does she like", "crush", "reply")
        self.check("crush <@7>", "crush", "mention")
        self.check("who is aman's crush", "crush", "name:aman")

    def test_self_gender(self):
        self.check("i'm a girl", "setgender", "self", "female")
        self.check("I am a boy", "setgender", "self", "male")

    def test_motivate(self):
        self.check("motivate me", "motivate", "self")
        self.check("motivate me for my exam", "motivate", "self")
        self.check("motivate her", "motivate", "reply")
        self.check("give me a pep talk", "motivate", "self")
        self.assertEqual(bi.motivation_focus("motivate me for my exam tomorrow"), "my exam tomorrow")
        self.assertEqual(bi.motivation_focus("motivate me"), "")

    def test_userinfo_only_for_people(self):
        self.check("who is aman", "userinfo", "name:aman")
        self.check("who is <@9>", "userinfo", "mention")
        self.assertIsNone(bi.parse("who is your creator"))

    def test_serverinfo(self):
        self.check("server info", "serverinfo")

    def test_never_moderation(self):
        for text in ("kick her", "ban <@1>", "warn him", "mute riya"):
            intent = bi.parse(text)
            self.assertTrue(intent is None or intent.name not in {"kick", "ban", "warn", "mute"}, text)


class MemberMatchTests(unittest.TestCase):
    MEMBERS = [
        (1, ["Riya", "riya_22", "Riya S"]),
        (2, ["Rohan", "rohan.k", ""]),
        (3, ["Aman", "amanx", "Aman Verma"]),
        (4, ["Amanda", "amanda1", ""]),
    ]

    def test_exact_and_prefix(self):
        self.assertEqual(bi.match_member_name("riya", self.MEMBERS), 1)
        self.assertEqual(bi.match_member_name("@Rohan", self.MEMBERS), 2)
        self.assertEqual(bi.match_member_name("aman", self.MEMBERS), 3)  # exact beats prefix
        self.assertEqual(bi.match_member_name("verma", self.MEMBERS), 3)

    def test_ambiguous_or_missing(self):
        self.assertIsNone(bi.match_member_name("r", self.MEMBERS))
        self.assertIsNone(bi.match_member_name("ro", [(1, ["Rohan"]), (2, ["Rosy"])]))
        self.assertIsNone(bi.match_member_name("zed", self.MEMBERS))


class MotivationTests(unittest.TestCase):
    def test_fallback_cycles(self):
        lines = {bi.motivation_fallback(i) for i in range(len(bi.MOTIVATION_LINES))}
        self.assertEqual(len(lines), len(bi.MOTIVATION_LINES))


if __name__ == "__main__":
    unittest.main()
