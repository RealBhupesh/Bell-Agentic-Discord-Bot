"""Regressions from Bell's main history and fixes shared by its development branches."""

import asyncio
import json
import math
import string
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from hypothesis import example, given, strategies as st

import bot
import discord


def guard(text):
    normalized, _ = bot._ai_mod_normalize_hinglish(text)
    return bot._ai_mod_heuristic_payload(text, normalized, corroborators={})["category"]


class GuardProperties(unittest.TestCase):
    @given(st.characters(categories=("Ll", "Lu", "Nd", "Mn", "Mc", "Me")), st.booleans())
    @example("İ", True)
    @example("\u0307", False)
    @example("é", True)
    @example("٣", False)
    @example("_", False)
    def test_unicode_word_fragments_are_whole_tokens(self, letter, before):
        fragment = letter + "upi" if before else "upi" + letter
        self.assertEqual(guard(f"{fragment} https://example.org"), "safe")

    @given(st.sampled_from(sorted(bot.AI_MOD_SCAM_HINTS)), st.sampled_from(["(", " ", "!", "."]))
    def test_whole_scam_phrases_still_trigger(self, hint, separator):
        self.assertEqual(guard(f"{separator}{hint}) https://example.org"), "scam_phishing")

    @given(st.text(string.ascii_lowercase, min_size=1, max_size=6))
    @example("s")
    @example("ish")
    def test_phrase_boundaries(self, affix):
        self.assertEqual(guard(f"{affix}kill yourself"), "safe")
        self.assertEqual(guard(f"kill yourself{affix}"), "safe")
        self.assertEqual(guard("kill yourself!"), "harassment_toxic")

    @given(st.sampled_from(["bc", "mc", "BC", "Mc"]), st.sampled_from(["idiot", "moron", "loser"]))
    def test_abbreviations_are_not_additional_abuse_hits(self, abbreviation, insult):
        self.assertEqual(guard(f"{abbreviation} {insult}"), "safe")

    @given(st.integers(1, 48), st.integers(0, 48))
    @example(19, 19)
    @example(20, 20)
    @example(20, 15)
    def test_caps_count_letters_only(self, size, uppercase):
        letters = (string.ascii_lowercase * 2)[:size]
        text = letters[:uppercase].upper() + letters[uppercase:] + " !!!"
        spam = size >= 20 and min(uppercase, size) * 4 > 3 * size
        self.assertEqual(guard(text), "spam_flood" if spam else "safe")

    @given(st.integers(1, 50), st.sampled_from(["a", "!", "🙂"]))
    def test_repeated_character_threshold(self, count, character):
        self.assertEqual(guard(character * count), "spam_flood" if count >= 12 else "safe")

    @given(st.one_of(st.floats(), st.text(), st.none(), st.integers()))
    @example(math.nan)
    @example(10**400)
    @example(1.01)
    @example(True)
    def test_model_scores_are_finite(self, value):
        risk = bot._ai_mod_risk_score(value)
        self.assertTrue(0 <= risk <= 1)
        if isinstance(value, bool) or (isinstance(value, (float, int)) and not 0 <= value <= 1):
            self.assertEqual(risk, 0)

    @given(st.sets(st.sampled_from(bot.AI_MOD_ACTION_ORDER)))
    def test_allowed_actions_roundtrip_including_empty(self, actions):
        with patch.object(bot, "write_json", return_value=True), patch.multiple(
            bot, MOD_CONFIG_CACHE={}, MOD_CONFIG_CACHE_TS=bot.time.monotonic()
        ):
            bot.set_guild_ai_guard_allowed_actions(7, actions)
            self.assertEqual(bot.get_guild_ai_guard_allowed_actions(7), actions)


class DiscordProperties(unittest.TestCase):
    @given(st.sampled_from(tuple(bot.bot.walk_commands())))
    def test_prefix_names_and_aliases_resolve_to_their_owner(self, command):
        for name in [command.name, *command.aliases]:
            qualified = f"{command.full_parent_name} {name}".strip()
            self.assertIs(bot.bot.get_command(qualified), command)

    def test_global_registration_limits(self):
        # Enumerate the full runtime registry, including every subcommand and alias.
        commands = list(bot.bot.walk_commands())
        self.assertGreaterEqual(len(commands), 168)
        self.assertIs(bot.bot.get_command("wipe"), bot.wipe_command)
        self.assertIs(bot.bot.tree.get_command("wipe"), bot.wipe_command.app_command)
        for command in commands:
            for name in [command.name, *command.aliases]:
                qualified = f"{command.full_parent_name} {name}".strip()
                self.assertIs(bot.bot.get_command(qualified), command)
        slash = bot.bot.tree.get_commands()
        self.assertEqual(len({cmd.name for cmd in slash}), len(slash))
        self.assertTrue(95 <= len(slash) <= 100)

    @given(st.text(min_size=1, max_size=300), st.integers(1, 64))
    @example("a\nb\nc", 1)
    def test_chunk_bound_and_order(self, text, limit):
        if not text.strip():
            return
        chunks = bot.split_message(text, max_len=limit)
        self.assertTrue(all(0 < len(chunk) <= limit for chunk in chunks))
        self.assertEqual("".join("".join(chunks).split()), "".join(text.split()))

    @given(st.integers(1, 6))
    def test_interaction_response_is_used_once(self, length):
        ctx = Mock(spec=bot.commands.Context)
        ctx.send = AsyncMock()
        ctx.channel = SimpleNamespace(send=AsyncMock())
        text = "x" * (1900 * length)
        asyncio.run(bot.send_chunked(ctx, text))
        ctx.send.assert_awaited_once_with("x" * 1900)
        self.assertEqual(ctx.channel.send.await_count, length - 1)

    @given(st.integers(1, 1000), st.integers(0, 100))
    @example(100, 84)
    @example(100, 85)
    def test_reranker_cannot_hide_a_clear_leader(self, score, percent):
        leader = {"member": Mock(spec=discord.Member, id=1), "heuristic_score": score}
        other = {"member": Mock(spec=discord.Member, id=2), "heuristic_score": score * percent / 100}
        expected = other if percent >= 85 else leader
        for _ in range(2):
            self.assertIs(bot._aicrush_pick_row([leader, other], 2), expected)
            self.assertIs(bot._aicrush_pick_row([leader, other], None), leader)


class ProviderProperties(unittest.TestCase):
    @given(st.dictionaries(st.text(max_size=8), st.text(max_size=40), max_size=8))
    def test_first_json_result_is_isolated(self, response):
        text = "Answer\n" + json.dumps(response) + '\n{"another": "result"}'
        self.assertEqual(bot._extract_first_json_object(text), response)

    @given(st.lists(st.integers(1, 7), min_size=1, max_size=12),
           st.lists(st.one_of(st.integers(1, 9), st.integers(1, 9).map(str), st.floats(),
                              st.sampled_from([True, False, "²", "1.5", None])), max_size=25))
    @example([1, 2, 2, 3], [True, 2.5, 3, 3, 2, "2", "²"])
    def test_ranking_is_a_stable_permutation(self, ids, ranking):
        candidates = [dict(candidate_id=uid, index=i) for i, uid in enumerate(ids)]
        expected = []
        remaining = list(candidates)
        for value in ranking:
            if type(value) in (int, str) and str(value).isdecimal():
                expected.extend(row for row in remaining if row["candidate_id"] == int(value))
                remaining = [row for row in remaining if row["candidate_id"] != int(value)]
        self.assertEqual(bot._apply_rank_order(candidates, ranking), expected + remaining)

    @given(st.sampled_from(["groq", "openrouter"]), st.booleans(), st.booleans())
    def test_only_shortlisted_ids_reach_the_ranking(self, provider, key, duo):
        field = "ranked_ids" if duo else "ranked_user_ids"
        payload = json.dumps({field: [True, 9, 2.5, 3, "2", 3, "²", float("inf"), "1"]})
        with patch.multiple(bot, AI_PROVIDER=provider, GROQ_API_KEY="fake" if key else "",
                            request_groq_completion=AsyncMock(return_value=payload),
                            request_ai_completion=AsyncMock(return_value=payload)):
            ranked = asyncio.run(bot._request_ranking(
                [], [{"candidate_id": i} for i in (1, 2, 3)], name="test", field=field, model="m", fallbacks=[],
            ))
            self.assertEqual(ranked, [3, 2, 1])
            request = bot.request_groq_completion if key else bot.request_ai_completion
            options = request.await_args.kwargs
            if provider == "groq" or key:
                schema = options["response_format"]["json_schema"]["schema"]
                self.assertEqual(schema["required"], [field, "summary"])
            else:
                self.assertIsNone(options.get("response_format"))

    @given(st.sampled_from([1, 2, "2", 3, 8, 9, 2.1, True, "²", None, float("inf")]),
           st.sampled_from([0.2, 0.8, 1.0, 100.0, float("nan"), True]))
    def test_rejected_picks_cannot_lend_their_reason_or_confidence(self, picked, score):
        members = [SimpleNamespace(id=i, display_name=str(i)) for i in range(1, 9)]
        candidates = [dict(member=member, heuristic_score=100 if member.id == 1 else 85 if member.id in (2, 8) else 1)
                      for member in members]
        context = SimpleNamespace(target_samples=[], target_topics=[])
        payload = json.dumps(dict(picked_user_id=picked, reason="model", confidence=score))
        with patch.object(discord, "Member", SimpleNamespace), patch.multiple(
            bot, GROQ_API_KEY="", request_ai_completion=AsyncMock(return_value=payload)
        ):
            result = asyncio.run(bot.rerank_aicrush_candidates_with_ai(
                members[0], target_gender=None, context=context, candidates=candidates, direction="admirer",
            ))
        if type(picked) in (int, str) and picked in (1, 2, "2"):
            expected = score if type(score) is float and 0 <= score <= 1 else 0
            self.assertEqual(result, (int(picked), "model", expected))
        else:
            self.assertEqual(result, (None, "", 0.0))
        value, band = bot._aicrush_confidence_from_pool(candidates, result[2])
        self.assertEqual(band, "high" if value >= 0.8 else "medium" if value >= 0.58 else "low")

    @given(st.lists(st.sampled_from(["", " m ", "m", "a", "b ", " c"]), max_size=15), st.booleans())
    def test_model_order_and_deduplication(self, names, groq):
        provider = "groq" if groq else "openrouter"
        configured = {f"{provider.upper()}_MODEL": "m", f"{provider.upper()}_FALLBACK_MODELS": ["a", "b"]}
        with patch.multiple(bot, **configured):
            actual = bot.get_model_try_order(provider, " chosen ", names)
            priority = ["chosen", *names, "m", "a", "b"] if names else ["chosen"]
            expected = []
            for name in priority:
                if name.strip() and name.strip() not in expected:
                    expected.append(name.strip())
            self.assertEqual(actual, expected)

    @given(st.booleans(), st.sampled_from([401, 404, 429, 500, 502, 503, 504, 200]))
    def test_fallback_requests_keep_options_and_stop_on_auth_failure(self, groq, status):
        models = []

        def post(url, headers, json):
            models.append(json["model"])
            self.assertEqual(json["response_format"], {"type": "json_object"})
            self.assertEqual("X-Title" in headers, not groq)
            self.assertEqual("reasoning_effort" in json, groq)
            return failed if len(models) == 1 else success

        failed = AsyncMock(status=status)
        failed.text.return_value = "malformed"
        failed.__aenter__.return_value = failed
        success = AsyncMock(status=200)
        success.text.return_value = json.dumps({"choices": [{"message": {"content": [{"type": "text", "text": "ok"}]}}]})
        success.__aenter__.return_value = success
        request = bot.request_groq_completion if groq else bot.request_openrouter_completion
        options = {"reasoning_effort": "high"} if groq else {}
        with patch.multiple(bot, GROQ_API_KEY="offline", OPENROUTER_API_KEY="offline"), patch.object(
            bot.aiohttp, "ClientSession"
        ) as session:
            session.return_value.__aenter__.return_value.post = post
            call = request([], model_override="first", fallback_models=["first", "next", "next"],
                           response_format={"type": "json_object"}, include_fallback_notice=False, **options)
            if status == 401:
                with self.assertRaisesRegex(RuntimeError, "401"):
                    asyncio.run(call)
                self.assertEqual(models, ["first"])
            else:
                self.assertEqual(asyncio.run(call), "ok")
                self.assertEqual(models, ["first", "next"])
