import asyncio
import copy
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from hypothesis import example, given, settings, strategies as st

import bell_persona
import bot
import crush_guess


identifiers = st.integers(1, 2**63)
json_values = st.recursive(
    st.none() | st.booleans() | st.integers() | st.text(max_size=16),
    lambda values: st.lists(values, max_size=4) | st.dictionaries(st.text(max_size=6), values, max_size=4),
    max_leaves=12,
)
documents = st.dictionaries(st.text(max_size=8), json_values, max_size=6)


class PersistenceProperties(unittest.TestCase):
    @given(documents, documents, st.booleans())
    @settings(max_examples=35)
    def test_replace_failure_preserves_the_last_complete_document(self, before, after, fail_primary):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            backup = path.with_suffix(".json.bak")
            self.assertTrue(bot.write_json(path, before))
            failing_path = path if fail_primary else backup
            replace = os.replace

            def fail_one(source, dest):
                if dest == failing_path:
                    raise OSError("injected replace failure")
                replace(source, dest)

            with patch("bell_state.os.replace", fail_one), patch.object(bot, "_log_persistence_error"):
                self.assertEqual(bot.write_json(path, after), not fail_primary)
            self.assertEqual(bot.read_json(path), before if fail_primary else after)
            self.assertEqual(json.loads(backup.read_text()), before)
            self.assertEqual(set(path.parent.iterdir()), {path, backup})
            self.assertTrue(bot.write_json(path, after))
            self.assertEqual(bot.read_json(path), after)

    @given(documents, st.sampled_from([b"{bad", b"null", b"[1]", b"\xff", None]))
    @settings(max_examples=25)
    def test_missing_or_invalid_primary_recovers_from_backup(self, payload, corruption):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            path.with_suffix(".json.bak").write_text(json.dumps(payload))
            if corruption is not None:
                path.write_bytes(corruption)
            self.assertEqual(bot.read_json(path), payload)
            path.write_text("{}")
            self.assertEqual(bot.read_json(path), {})

    @given(identifiers, st.booleans(), documents)
    def test_failed_mod_config_is_not_visible(self, guild, before, extra):
        original = {str(guild): {"self_wipe_enabled": before, "extra": extra}}
        with patch.multiple(bot, MOD_CONFIG_CACHE=copy.deepcopy(original), MOD_CONFIG_CACHE_TS=bot.time.monotonic()):
            proposed = bot.load_mod_config()
            proposed[str(guild)]["extra"].clear()
            with patch.object(bot, "write_json", return_value=False):
                with self.assertRaises(bot.commands.CommandError):
                    bot.save_mod_config(proposed)
                with self.assertRaises(bot.commands.CommandError):
                    bot.set_guild_self_wipe_enabled(guild, not before)
            self.assertEqual(bot.load_mod_config(), original)
            self.assertEqual(bot.get_guild_self_wipe_enabled(guild), before)

    @given(st.sampled_from(["aicrush", "altfinder", "socialintel", "ai_mod", "business", "engagement"]))
    def test_failed_flush_is_retried(self, name):
        dirty = name.upper() + "_STATE_DIRTY"
        flush = getattr(bot, f"flush_{name}_state")
        with patch.object(bot, dirty, True), patch.object(bot, "write_json", side_effect=[False, True]) as write:
            asyncio.run(flush())
            self.assertTrue(getattr(bot, dirty))
            asyncio.run(flush())
            self.assertFalse(getattr(bot, dirty))
            asyncio.run(flush())
            self.assertEqual(write.call_count, 2)

    @given(st.lists(st.tuples(st.integers(1, 3), st.integers(1, 8), st.booleans()), min_size=1, max_size=20))
    @settings(max_examples=30)
    def test_opt_outs_survive_restarts_and_remain_guild_local(self, changes):
        expected = {guild: set() for guild in (1, 2, 3)}
        with tempfile.TemporaryDirectory() as directory:
            stores = [kind(Path(directory) / kind.__name__) for kind in (bell_persona.RoastSettings, crush_guess.CrushState)]
            for guild, user, opted_out in changes:
                if opted_out:
                    expected[guild].add(user)
                else:
                    expected[guild].discard(user)
                for store in stores:
                    self.assertTrue(store.set_opt_out(guild, user, opted_out))
            for store in stores:
                restarted = type(store)(store.path)
                for guild, users in expected.items():
                    self.assertEqual(restarted.opted_out_set(guild), users)
                self.assertLessEqual(set(restarted.data), {"opt_out", "levels", "notice"})

    @given(identifiers, identifiers)
    def test_legacy_index_data_survives_load(self, guild, uid):
        key = str(guild)
        before = {"guilds": {key: {"users": {str(uid): {"message_count": 7}}, "edges": {"sample": {}}}}}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "aicrush_state.json"
            path.write_text(json.dumps(before))
            with patch.multiple(bot, AICRUSH_STATE_FILE=path, AICRUSH_STATE={}, AICRUSH_STATE_DIRTY=False):
                bot.load_aicrush_state()
                row = bot.get_guild_aicrush_state(guild)
                self.assertEqual(row["users"], before["guilds"][key]["users"])
                self.assertEqual(row["edges"], before["guilds"][key]["edges"])
                self.assertEqual(json.loads(path.read_text()), before)
                self.assertIs(row, bot.get_guild_aicrush_state(guild))


class ConfigurationProperties(unittest.TestCase):
    @given(st.booleans(), st.sampled_from(["automod", "engagement_limits", "welcome_concierge", "modguard",
                                           "auto_loops", "quest_mode", "moderation_escalation", "business"]))
    def test_legacy_boolean_variants_stay_guild_local(self, enabled, name):
        config = {"1": {name + "_enabled": " Enabled " if enabled else "OFF"}}
        getter = getattr(bot, f"get_guild_{name}_enabled")
        setter = getattr(bot, f"set_guild_{name}_enabled")
        with patch.multiple(bot, MOD_CONFIG_CACHE=config, MOD_CONFIG_CACHE_TS=bot.time.monotonic()), patch.object(
            bot, "write_json", return_value=True
        ):
            setter(2, not enabled)
            self.assertEqual(getter(1), enabled)
            self.assertEqual(getter(2), not enabled)

    @given(json_values)
    @example({"levels": {"1": ["off"]}, "opt_out": {"1": [True, 5]}})
    @settings(max_examples=30)
    def test_bad_settings_do_not_crash_startup(self, payload):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            path.write_text(json.dumps(payload))
            self.assertIn(bell_persona.RoastSettings(path).level(1), bell_persona.LEVELS)
            state = crush_guess.CrushState(path)
            self.assertTrue(all(type(uid) is int for uid in state.opted_out_set(1)))


class CounterProperties(unittest.TestCase):
    @given(st.integers(1, 10**7), st.one_of(st.none(), st.integers(-1, 10**7), st.just("invalid")))
    def test_stale_counters_never_reuse_live_ids(self, existing, stored):
        def key(prefix):
            return f"{prefix}-{existing:06}"

        expected = max(existing + 1, stored if isinstance(stored, int) else 1)
        mod = bot._sanitize_ai_mod_state({
            "cases": {key("CASE"): {}}, "appeals": {key("APL"): {}},
            "meta": {"next_case": stored, "next_appeal": stored},
        })
        business = bot._sanitize_business_state({
            "meta": {"next_ids": dict.fromkeys(bot.BUSINESS_ID_PREFIXES, stored)},
            "auctions": {"active": {key("AUC"): {}}}, "trades": {"open": {key("TRD"): {}}},
            "ledger": [{"id": key("TX")}], "users": {"1": {"loans": [{"id": key("LN")}]}},
            "businesses": {"registry": {key("BIZ"): {}}},
        })
        with patch.multiple(bot, AI_MOD_STATE=mod, BUSINESS_STATE=business,
                            AI_MOD_STATE_DIRTY=False, BUSINESS_STATE_DIRTY=False):
            self.assertEqual(bot._ai_mod_next_case_id(), f"CASE-{expected:06}")
            self.assertEqual(bot._ai_mod_next_appeal_id(), f"APL-{expected:06}")
            for kind, prefix in bot.BUSINESS_ID_PREFIXES.items():
                self.assertEqual(bot._business_next_id(kind), f"{prefix}-{expected:06}")
                self.assertEqual(bot._business_next_id(kind), f"{prefix}-{expected + 1:06}")
