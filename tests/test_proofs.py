"""Exhaustive decision tables and exact arithmetic proofs. See docs/verification.md."""

import itertools
import math
import unittest
from types import SimpleNamespace as Obj
from unittest.mock import patch

import z3

import bell_persona
import bot
import message_wipe


BITS = (False, True)
ACTIONS = ("warn", "delete", "timeout", "kick", "ban")
POLICY = {"moderate": (0.78, 0.90, 0.97), "moderate_strict": (0.72, 0.86, 0.95), "strict": (0.68, 0.82, 0.93)}
CATEGORIES = ("safe", "spam_flood", "harassment_toxic", "scam_phishing", "raid_behavior")


class FiniteDecisionProofs(unittest.TestCase):
    def test_guard_decision_table(self):
        """Partition [0, 1] at every score comparison in the selector."""
        self.assertEqual(set(CATEGORIES), bot.AI_MOD_CATEGORIES)
        self.assertEqual(set(POLICY), set(bot.AI_MOD_THRESHOLDS_BY_STRICTNESS))
        self.assertEqual(ACTIONS, bot.AI_MOD_ACTION_ORDER)
        permissions = [set(itertools.compress(ACTIONS, bits)) for bits in itertools.product(BITS, repeat=5)]
        for strictness, (high, very_high, extreme) in POLICY.items():
            edges = (0.56, high, very_high, extreme)
            scores = (0, 1, *edges, *(math.nextafter(x, 0) for x in edges))
            for repeat in BITS:
                with patch.object(bot, "_ai_mod_severe_repeat_offender", lambda *_: repeat):
                    for category, layer, score, allowed, evidence in itertools.product(
                        CATEGORIES, range(6), scores, permissions, BITS,
                    ):
                        result = bot._ai_mod_select_actions(
                            guild_id=1, user_id=2, category=category, risk_score=score,
                            strictness=strictness, layer=layer, allowed_actions=allowed,
                            corroborators={"corroborator_count": 2, "repeated_fingerprint": evidence},
                        )
                        fraud = category in {"scam_phishing", "raid_behavior"}
                        if category == "safe" or layer < 2 or score < 0.56:
                            expected = ()
                        elif layer == 2 or score < high:
                            expected = ("warn",)
                        elif layer >= 4 and fraud and evidence and score >= extreme and "ban" in allowed:
                            expected = ("delete", "ban")
                        elif layer >= 4 and repeat and score >= very_high:
                            expected = ("delete", "timeout", "kick")
                        elif fraud or score >= very_high:
                            expected = ("delete", "timeout")
                        else:
                            expected = ("delete",)
                        self.assertEqual(result, [action for action in expected if action in allowed],
                                         (category, layer, score, allowed, evidence, strictness, repeat))

    def test_autoban_requires_two_corroborators_and_a_qualifying_signal(self):
        keys = ("repeated_fingerprint", "cross_channel_spread", "repeated_domain_cluster")
        for flags, count, permission in itertools.product(itertools.product(BITS, repeat=3), (0, 1, 2, 3), BITS):
            result = bot._ai_mod_allow_autoban(
                category="scam_phishing", risk_score=1.0, layer=4, strictness="strict",
                allowed_actions={"ban"} if permission else set(),
                corroborators=dict(zip(keys, flags), corroborator_count=count),
            )
            self.assertEqual(result, permission and count >= 2 and any(flags))

    def test_invalid_scores_never_trigger_automatic_moderation(self):
        for score in (-math.inf, -1.0, math.nan, math.inf, 1.01):
            for category in CATEGORIES:
                self.assertFalse(bot._ai_mod_select_actions(
                    guild_id=1, user_id=2, category=category, risk_score=score, layer=5, strictness="strict",
                    allowed_actions=set(ACTIONS), corroborators={"corroborator_count": 3, "repeated_fingerprint": True},
                ))

    def test_all_channel_permission_assignments(self):
        keys = ("view_channel", "read_message_history", "manage_messages")
        for bits in itertools.product(BITS, repeat=7):
            bot_perms = Obj(**dict(zip(keys, bits[:3])))
            actor = Obj(**dict(zip(keys, bits[3:6])))
            channel = Obj(permissions_for=lambda member: member)
            self.assertEqual(bot._can_wipe_channel(channel, bot_perms, actor, bits[6]),
                             all(bits[:5]) and (bits[5] or bits[6]))
            self.assertFalse(bot._can_wipe_channel(channel, None, actor, bits[6]))
            self.assertFalse(bot._can_wipe_channel(channel, bot_perms, None, bits[6]))

    def test_persona_activation_and_prompt_agree_for_all_gate_inputs(self):
        for level, opted_out, distress, protected in itertools.product(bell_persona.LEVELS, BITS, BITS, BITS):
            options = dict(author_opted_out=opted_out, user_text="I want to die" if distress else "Hello")
            active = level in {"roast", "light"} and not opted_out and not distress
            prompt = bell_persona.build_system_prompt("Base", level, protected_mentions=int(protected), **options)
            self.assertEqual(bell_persona.persona_active(level, **options), active)
            self.assertEqual(bell_persona.PERSONA_BASE in prompt, active)
            self.assertEqual(bell_persona.PERSONA_LIMITS in prompt, active)
            self.assertEqual(bell_persona.NEUTRAL_NOTE in prompt, not active)
            self.assertEqual("do not joke about anyone other" in prompt, active and protected)


class ArithmeticProofs(unittest.TestCase):
    """Check satisfiable preconditions, then ask for a counterexample to each claim."""

    def prove(self, assumptions, claim):
        solver = z3.Solver()
        solver.add(*assumptions)
        self.assertEqual(solver.check(), z3.sat, "inconsistent assumptions")
        solver.add(z3.Not(claim))
        result = solver.check()
        if result == z3.sat:
            self.fail(f"Counterexample: {solver.model()}")
        self.assertEqual(result, z3.unsat, solver.reason_unknown())

    def test_cash_and_asset_transfers_conserve_balances_less_the_fee(self):
        sender, buyer, offer, price, rate = z3.Reals("sender buyer offer price rate")
        after, other = bot._transfer_balances(sender, buyer, offer, price, rate)
        self.prove(
            [sender >= offer, offer >= 0, buyer >= price, price >= 0, rate >= 0, rate <= 0.25],
            z3.And(after >= 0, other >= 0, after + other + price * rate == sender + buyer),
        )

    def test_round_trip_at_fixed_price_cannot_create_cash(self):
        value, rate = z3.Reals("value fee")
        for kind, market in bot.ASSET_MARKETS.items():
            with self.subTest(kind=kind):
                purchase, buy_fee = bot._order_gross_and_fee(value, market, rate, True)
                sale, sell_fee = bot._order_gross_and_fee(value, market, rate, False)
                debit, credit = purchase + buy_fee, sale - sell_fee
                self.prove([value > 0, rate >= 0, rate <= 0.25],
                           z3.And(debit > value, credit < value, credit > 0,
                                  credit * (1 - market.flip_penalty) > 0,
                                  credit * (1 - market.flip_penalty) <= credit))

    def test_newest_first_pruning_lemma_with_stable_ties(self):
        # Any retained match outranks every later row once the cutoff is reached.
        kept, cutoff, head, later, visit, new_visit = z3.Ints("kept cutoff head later visit new_visit")
        self.prove([kept >= cutoff, cutoff >= head, head >= later, visit < new_visit],
                   z3.Or(kept > later, z3.And(kept == later, visit < new_visit)))

    def test_chunk_membership_is_total_unique_and_bounded(self):
        size = message_wipe.BULK_CHUNK_SIZE
        self.assertTrue(1 <= size <= 100)
        count, index, block = z3.Ints("count index block")
        owner = index / size
        start = owner * size
        blocks = (count + size - 1) / size
        self.prove([count > 0, index >= 0, index < count],
                   z3.And(owner >= 0, owner < blocks, start <= index, index < start + size,
                          z3.Implies(z3.And(block * size <= index, index < (block + 1) * size), block == owner)))

    def test_backfill_preserves_raw_budget_and_full_pages_progress(self):
        fetched, cap, page, received, bots = z3.Ints("fetched cap page received bots")
        limit = z3.If(page < cap - fetched, page, cap - fetched)
        self.prove([fetched >= 0, cap > fetched, page >= 1, bots >= 0, received >= bots, received <= limit],
                   z3.And(fetched + received <= cap, received - bots >= 0,
                          z3.Implies(received == limit, fetched + received > fetched)))
