"""Help indexes must preserve search, enforce visibility and follow file edits."""

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from hypothesis import example, given, settings, strategies as st

import bot


class HelpProperties(unittest.TestCase):
    @given(st.text(max_size=80), st.integers(-1, 12), st.booleans())
    @example("start trading stocks", 2, True)
    @example("new player", 1, True)
    def test_guide_selection_is_unique_bounded_and_stable(self, text, limit, business):
        lookup = bot.retrieve_business_help_chunks if business else bot.retrieve_general_guide_chunks
        guide = bot.BUSINESS_HELP_KB if business else bot.BOT_GUIDE_KB
        chosen = lookup(text, limit=limit)
        self.assertTrue(1 <= len(chosen) <= max(1, limit))
        self.assertEqual(len({row["id"] for row in chosen}), len(chosen))
        self.assertTrue(all(row in guide for row in chosen))
        self.assertEqual(chosen, lookup("  " + "   ".join(text.split()), limit=12)[:max(1, limit)])

    @given(st.sampled_from(["altfinder", "arcreport", "bizadmin", "driftcheck", "funmode", "suspect",
                            "suspectshow", "suspectclear", "mute", "ban", "wipe"]),
           st.sampled_from([{}, {"mod_only": False}, {"summary": "Updated explanation"}]))
    def test_overrides_cannot_expose_moderator_usage(self, name, changes):
        found = bot._discover_capability_commands()
        overrides = bot._sanitize_capabilities_overrides_payload({"commands": {name: changes}})
        entry = bot._merge_capability_commands(found, overrides)[name]
        self.assertEqual(entry["domain"], found[name]["domain"])
        self.assertTrue(entry["mod_only"])
        catalog = {"commands": {name: entry}}
        query = bot.parse_capability_query("how do I use " + name, catalog)
        def render(is_mod):
            return bot.build_capability_query_response(query, catalog, requester_is_mod=is_mod)

        self.assertNotIn(entry["usage"], render(False))
        self.assertIn(entry["usage"], render(True))

    @given(st.lists(st.sampled_from(["what", "can", "you", "do", "how", "help", "me", "with", "use",
                                     "ban", "moderation", "which", "command", "commands", "capabilities",
                                     "ai", "i", "cmd", "chat", "other"]), min_size=1, max_size=8))
    @example(["how", "do", "i", "use", "ban"])
    @example(["what", "can", "you", "do"])
    def test_chat_routing_parses_questions_once_and_charges_once(self, words):
        text = "   ".join(words)
        catalog = bot._sanitize_capabilities_catalog_payload({"commands": {"ban": {"mod_only": True}}})
        accepted = bot.parse_capability_query(text, catalog) is not None
        message = SimpleNamespace(channel=object(), author=object())
        with patch.object(bot, "parse_capability_query", wraps=bot.parse_capability_query) as parser, \
                patch.object(bot, "get_capabilities_catalog", return_value=catalog), \
                patch.object(bot, "enforce_fun_rate_limit_message", return_value=True) as quota, \
                patch.object(bot, "is_moderator", return_value=False), patch.object(bot, "send_chunked", AsyncMock()) as send:
            self.assertEqual(asyncio.run(bot._answer_capability_question(message, text)), accepted)
            self.assertLessEqual(parser.call_count, 1)
            self.assertEqual(quota.await_count, int(accepted))
            self.assertEqual(send.await_count, int(accepted))

    @given(st.text("abcdef", min_size=1, max_size=32))
    @settings(max_examples=10)
    def test_atomic_edit_wins_over_cache_and_partial_edits_keep_last_good_copy(self, summary):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "overrides.json"
            output = path.with_name("catalog.json")
            with patch.multiple(bot, CAPABILITIES_OVERRIDES_FILE=path, CAPABILITIES_CATALOG_FILE=output, _CATALOG=None):
                path.write_text("{}")
                initial = bot.get_capabilities_catalog()
                self.assertIs(initial, bot.get_capabilities_catalog())
                bot.atomic_write(path, json.dumps({"commands": {"ban": {"summary": summary}}}))
                for invalid in (None, b"{", b"\xff"):
                    if invalid is not None:
                        path.write_bytes(invalid)
                    catalog = bot.get_capabilities_catalog()
                    self.assertEqual(catalog["commands"]["ban"]["summary"], summary)
                    self.assertEqual(json.loads(output.read_text()), catalog)
                output.write_text("malformed")
                self.assertEqual(bot.get_capabilities_catalog()["commands"]["ban"]["summary"], summary)
                self.assertTrue(json.loads(output.read_text())["commands"])
