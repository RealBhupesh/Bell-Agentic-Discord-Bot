"""Check economy mutations against independent cash, inventory and ranking models."""

import asyncio
import copy
import math
import time
import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import discord
from discord.ext import commands
from discord.ext.commands.view import StringView
from hypothesis import example, given, settings, strategies as st

import bot


@contextmanager
def economy(users=None):
    state = bot._sanitize_business_state({"users": users or {}})
    with patch.multiple(
        bot, BUSINESS_STATE=state, BUSINESS_STATE_DIRTY=False, BUSINESS_STATE_LOCK=asyncio.Lock(),
        BUSINESS_TX_ROLLBACK_CACHE={}, BUSINESS_LAST_COMMAND_TS={}, BUSINESS_COMMAND_COOLDOWN_SECONDS=0,
        BUSINESS_ENABLE_COMMODITIES=True, BUSINESS_ENABLE_CRYPTO=True, BUSINESS_ENABLE_PRIVATE_BUSINESSES=True,
        MOD_CONFIG_CACHE={"1": {"business_enabled": True}}, MOD_CONFIG_CACHE_TS=time.monotonic(),
    ):
        yield state


def context(uid=1):
    author = Mock(spec=discord.Member, id=uid, bot=False, display_name="Alex", mention=f"<@{uid}>")
    guild = SimpleNamespace(id=1, get_member=lambda _: None)
    message = SimpleNamespace(author=author, guild=guild, channel=Mock(id=8), _state=bot.bot._connection)
    ctx = commands.Context(message=message, bot=bot.bot, view=StringView(""))
    ctx.send = AsyncMock()
    return ctx


def order(side, kind, symbol, qty):
    return bot._business_execute_order(side, user_id=1, guild_id=1, asset_type=kind,
                                       symbol=symbol, qty=qty, source="test")


class EconomyProperties(unittest.TestCase):
    @given(st.sampled_from(["portfolio", "commodity_portfolio", "crypto_portfolio", "loans", "daily",
                            "properties", "business_ids", "cooldowns", "flags", "realized_pnl"]))
    def test_legacy_accounts_have_independent_containers(self, field):
        with economy({"1": {}, "2": {}}):
            a, b = (bot._business_get_user(i) for i in (1, 2))
            self.assertIsNot(a[field], b[field])
            self.assertIs(a, bot._business_get_user(1))

    @given(st.lists(st.integers(0, 500), min_size=1, max_size=40), st.sampled_from(["networth", "cash", "income"]))
    @settings(max_examples=40)
    @example([8] * 18, "networth")
    def test_leaderboard_matches_stable_full_sort_and_does_not_rebuild_state(self, balances, metric):
        with economy() as state:
            expected = {}
            for i, cash in enumerate(balances, 1):
                user = bot._business_get_user(i)
                user.update(cash=float(cash), income_total=cash * 2, loans=[{"balance": 12}, {"balance": 50, "status": "paid"}])
                for kind, price in zip(("stock", "commodity", "crypto"), (10, 20, 30)):
                    symbol, asset = next(iter(bot._business_get_asset_book(kind).items()))
                    asset["price"] = price
                    bot._business_add_asset_to_user(user, kind, symbol, cash, 0)
                state["real_estate"]["plots"]["p"] = {"base_price": 100, "tier": 2}
                state["businesses"]["registry"]["b"] = {"base_value": 100, "employees": 2, "debt": 100}
                user.update(properties=["p"], business_ids=["b"])
                net = cash * 61 + 170 + 840 - 12
                expected[i] = {"cash": cash, "income": cash * 2, "networth": net}[metric]
            ctx = context()
            with patch.object(bot, "_sanitize_business_state", side_effect=AssertionError("hot path migration")):
                asyncio.run(bot.business_leaderboard_command.callback(ctx, metric))
            rows = ctx.send.await_args.args[0].splitlines()[1:]
            top = sorted(expected, key=expected.get, reverse=True)[:10]
            self.assertEqual(rows, [f"{rank}. **{i}** - `{expected[i]:,}`" for rank, i in enumerate(top, 1)])

    @given(st.sampled_from(["stock", "commodity", "crypto"]), st.integers(1, 100),
           st.sampled_from([0, 1199, 1200, 10**7]), st.integers(0, 25))
    @example("stock", 1, 1200, 0)
    def test_inventory_fees_hold_period_and_no_weekly_double_tax(self, kind, qty, seconds, rate):
        with economy() as state:
            user = bot._business_get_user(1)
            user["cash"] = 100_000.0
            symbol, asset = next(iter(bot._business_get_asset_book(kind).items()))
            asset["price"] = 100
            state["tax"].update(capital_gains_short_rate=rate / 100, capital_gains_long_rate=rate / 200)
            state["governance"]["transaction_fee_rate"] = 0.01
            spread, flip = {"stock": (0.003, 0.012), "commodity": (0.004, 0.016), "crypto": (0.006, 0.022)}[kind]
            with patch.object(bot, "_business_now_ts", return_value=100):
                self.assertTrue(order("buy", kind, symbol, qty)[0])
            purchase = qty * 100 * (1 + spread)
            self.assertAlmostEqual(user["cash"], 100_000 - purchase * 1.01)
            before = copy.deepcopy(user)
            self.assertFalse(order("sell", kind, symbol, qty + 1)[0])
            self.assertEqual(user, before)
            asset["price"] = 150
            with patch.object(bot, "_business_now_ts", return_value=100 + seconds):
                self.assertTrue(order("sell", kind, symbol, qty)[0])
            sale = qty * 150 * (1 - spread)
            expected = 100_000 - purchase * 1.01 + sale * 0.99 * (1 - flip if seconds < 1200 else 1)
            tax = (sale - purchase) * rate / (200 if seconds >= bot.BUSINESS_CAPITAL_GAINS_LONG_HOLD_DAYS * 86400 else 100)
            self.assertAlmostEqual(user["cash"], expected)
            self.assertAlmostEqual(user["tax_liability"], tax)
            self.assertFalse(user[bot._business_holding_field(kind)])
            self.assertAlmostEqual(sum(t["amount"] for t in state["ledger"]), expected - 100_000)
            bot._business_apply_weekly_tax_credit_cycle()
            self.assertAlmostEqual(user["tax_liability"], tax)

    @given(st.integers(1, 100), st.sampled_from(["buy", "sell"]), st.booleans())
    def test_reverse_is_single_use_and_restores_cost_basis(self, qty, side, changed):
        with economy() as state:
            user = bot._business_get_user(1)
            user["cash"] = 100_000.0
            symbol, asset = next(iter(bot._business_get_asset_book("stock").items()))
            asset["price"] = 80
            bot._business_add_stock_to_user(user, symbol, qty, 30 * qty)
            original = bot._stock_snapshot(user, symbol)
            self.assertTrue(order(side, "stock", symbol, qty)[0])
            tid = state["ledger"][-1]["id"]
            if changed:
                bot._business_add_stock_to_user(user, symbol, 1, 7)
            current = copy.deepcopy(user)
            bot._business_reverse_stock(tid, 9)
            if changed:
                self.assertEqual(user, current)
            else:
                self.assertEqual(bot._stock_snapshot(user, symbol), original)
                self.assertAlmostEqual(user["cash"], 100_000.0)
            after = copy.deepcopy(state)
            bot._business_reverse_stock(tid, 9)
            self.assertEqual(state, after)

    @given(st.integers(1, 5000), st.integers(1, 5000), st.integers(1, 1000000))
    @example(100, 200, 29999)
    def test_loan_principal_conserves_net_worth_even_for_small_remainders(self, first, second, cents):
        with economy():
            user = bot._business_get_user(1)
            user["cash"] = 100_000.0
            for amount in (first, second):
                self.assertTrue(bot._business_issue_loan(1, amount)[0])
            paid, _ = bot._business_repay_loans_from_cash(1, cents / 100, source="test")
            self.assertAlmostEqual(paid, min(first + second, cents / 100))
            self.assertAlmostEqual(bot._business_networth(1), 100_000.0)
            self.assertAlmostEqual(user["loans"][0]["balance"], max(0, first - paid))

    @given(st.integers(0, 20), st.integers(0, 30))
    def test_single_claim_each_utc_day(self, gap, streak):
        with economy() as state:
            now = datetime(2026, 1, 1, tzinfo=timezone.utc)
            user = bot._business_get_user(1)
            user["daily"].update(day=(now - timedelta(days=gap)).date().isoformat(), streak=streak)
            with patch.object(bot, "datetime") as clock:
                clock.now.return_value = now
                success, amount, new_streak = bot._business_take_daily_claim(1, 5)
                self.assertEqual(success, gap != 0)
                self.assertEqual(new_streak, streak if gap == 0 else streak + 1 if gap == 1 else 1)
                self.assertFalse(bot._business_take_daily_claim(1, 6)[0])
            self.assertEqual(len(state["ledger"]), int(success))
            self.assertAlmostEqual(user["cash"], bot.BUSINESS_STARTER_CASH + amount)

    @given(st.sampled_from([math.nan, math.inf, -math.inf, 0.0, -1.0]))
    def test_invalid_amounts_do_not_enter_the_ledger(self, invalid):
        with economy() as state:
            user = bot._business_get_user(1)
            user["loans"] = [{"balance": 80}]
            user["tax_liability"] = 100
            before = copy.deepcopy(state)
            self.assertFalse(bot._business_issue_loan(1, invalid)[0])
            self.assertEqual(bot._business_repay_loans_from_cash(1, invalid, source="test"), (0, 0))
            asyncio.run(bot.business_filetax_command.callback(context(), invalid))
            self.assertEqual(state, before)

    @given(st.integers(0, 7), st.booleans())
    def test_business_limits_match_in_chat_and_commands(self, current, frozen):
        with economy() as state:
            user = bot._business_get_user(1)
            user.update(cash=100_000, business_ids=list(map(str, range(current))), frozen=frozen)
            kind = next(iter(state["businesses"]["profiles"]))
            ctx = context()
            before = copy.deepcopy(state)
            asyncio.run(bot.business_start_biz_command.callback(ctx, kind, name="example"))
            after = copy.deepcopy(bot._business_get_user(1))
            self.assertEqual(len(after["business_ids"]), current + int(not frozen and current < 6))
            with patch.object(bot, "BUSINESS_STATE", before), patch.object(bot.bot, "get_context", AsyncMock(return_value=ctx)):
                handled = asyncio.run(bot.handle_business_conversational_request(ctx.message, f"start business {kind} example"))
                self.assertTrue(handled)
                self.assertEqual(bot._business_get_user(1), after)


class TransferProperties(unittest.TestCase):
    @given(st.integers(1, 120), st.integers(0, 120), st.sampled_from(["won", "unsold", "frozen", "insufficient"]))
    @settings(max_examples=45)
    @example(3, 0, "unsold")
    def test_stock_auction_settles_once_and_preserves_escrow(self, qty, retained, outcome):
        with economy() as state:
            seller, buyer = bot._business_get_user(1), bot._business_get_user(2)
            symbol = next(iter(state["market"]["stocks"]))
            bot._business_add_stock_to_user(seller, symbol, qty + retained, 30 * (qty + retained))
            initial = copy.deepcopy(seller["portfolio"])
            asyncio.run(bot.business_auction_start_command.callback(context(), "stock", symbol, 100, 15, qty))
            aid = next(iter(state["auctions"]["active"]))
            if outcome != "unsold":
                asyncio.run(bot.business_bid_command.callback(context(2), aid, 100))
            if outcome == "insufficient":
                buyer["cash"] = 0
            if outcome == "frozen":
                buyer["frozen"] = True
            cash = seller["cash"] + buyer["cash"]
            asyncio.run(bot._business_settle_auction(aid, reason="test"))
            if outcome == "won":
                self.assertEqual(buyer["portfolio"][symbol]["qty"], qty)
                self.assertEqual(seller["portfolio"].get(symbol, {}).get("qty", 0), retained)
                self.assertAlmostEqual(buyer["portfolio"][symbol]["avg_cost"] * qty, 100)
                fee = 100 * bot._business_rates_for_guild(1)["transaction_fee_rate"]
                self.assertAlmostEqual(seller["cash"] + buyer["cash"], cash - fee)
            else:
                self.assertEqual(seller["portfolio"], initial)
                self.assertFalse(buyer["portfolio"])
                self.assertEqual(seller["cash"] + buyer["cash"], cash)
            self.assertNotIn(aid, state["auctions"]["active"])
            after = copy.deepcopy(state)
            asyncio.run(bot._business_settle_auction(aid, reason="test"))
            self.assertEqual(state, after)

    @given(st.sampled_from(["stock", "cash", "property"]),
           st.sampled_from(["success", "frozen", "expired", "guild", "wrong_user", "unavailable"]))
    def test_trade_revalidates_participants_price_inventory_and_ownership(self, kind, outcome):
        with economy() as state:
            estate = state["real_estate"]
            seller, receiver = bot._business_get_user(1), bot._business_get_user(2)
            seller["cash"] = receiver["cash"] = 500
            if kind == "property":
                asset = next(iter(estate["plots"]))
                bot._transfer_plot(asset, 1)
                asyncio.run(bot.business_sell_property_command.callback(context(), asset, 200))
            else:
                asset = next(iter(state["market"]["stocks"]))
                bot._business_add_stock_to_user(seller, asset, 1, 5)
            asyncio.run(bot.business_trade_command.callback(context(), context(2).author, kind, asset, 1, 100))
            tid = next(iter(state["trades"]["open"]))
            if outcome == "frozen":
                bot._business_set_user_frozen(1, True)
            if outcome == "expired":
                state["trades"]["open"][tid]["expires_ts"] = 0
            if outcome == "unavailable":
                seller.update(cash=0, portfolio={})
                if kind == "property":
                    asyncio.run(bot.business_auction_start_command.callback(context(), "property", asset, 100, 5))
                    self.assertNotIn(asset, estate["listed_properties"])
            before = copy.deepcopy(state["users"])
            result = bot._accept_trade(tid, 2 if outcome == "guild" else 1, 3 if outcome == "wrong_user" else 2)
            if outcome != "success":
                self.assertIsInstance(result, str)
                self.assertEqual(state["users"], before)
                return
            self.assertNotIn(tid, state["trades"]["open"])
            fee = 100 * bot._business_rates_for_guild(1)["transaction_fee_rate"]
            self.assertAlmostEqual(seller["cash"] + receiver["cash"], 1000 - fee)
            if kind == "property":
                self.assertNotIn(asset, estate["listed_properties"])
                self.assertEqual(estate["plots"][asset]["owner_id"], "2")
                self.assertNotIn(asset, seller["properties"])
                self.assertIn(asset, receiver["properties"])
            elif kind == "stock":
                self.assertEqual(receiver["portfolio"][asset]["avg_cost"], 100)
            after = copy.deepcopy(state)
            self.assertIsInstance(bot._accept_trade(tid, 1, 2), str)
            self.assertEqual(state, after)

    @given(st.sampled_from(["stock", "commodity", "crypto"]), st.sampled_from(["buy", "sell"]),
           st.sampled_from(["success", "frozen", "halted", "paused", "over_limit"]))
    def test_both_order_paths_agree_and_release_lock_before_reply(self, kind, side, outcome):
        with economy() as state:
            user = bot._business_get_user(1)
            symbol, asset = next(iter(bot._business_get_asset_book(kind).items()))
            asset["price"] = 10.0
            user["cash"] = 1000.0
            user["frozen"] = outcome == "frozen"
            state["governance"]["market_paused"] = outcome == "paused"
            state["market_halts"]["market"]["remaining_ticks"] = int(outcome == "halted")
            bot._business_add_asset_to_user(user, kind, symbol, 2, 10)
            ctx = context()

            async def send(text):
                self.assertFalse(bot.BUSINESS_STATE_LOCK.locked())
                self.assertIsInstance(text, str)

            ctx.send.side_effect = send
            qty = bot.ASSET_MARKETS[kind].limit + 1 if outcome == "over_limit" else 1
            original = copy.deepcopy(state)
            command = getattr(bot, f"business_{side}_{kind}_command")
            asyncio.run(command.callback(ctx, symbol, qty))
            self.assertEqual(len(state["ledger"]), int(outcome == "success"))
            with patch.object(bot, "BUSINESS_STATE", original), patch.object(bot.bot, "get_context", AsyncMock(return_value=ctx)):
                self.assertTrue(asyncio.run(bot.handle_business_conversational_request(ctx.message, f"{side} {qty} {symbol}")))
                self.assertEqual(bot._business_get_user(1), user)
            self.assertEqual(ctx.send.await_count, 2)

    def test_every_symbol_beats_partial_names_in_other_markets(self):
        with economy():
            for kind in bot.ASSET_MARKETS:
                for symbol in bot._business_get_asset_book(kind):
                    self.assertEqual(bot._business_resolve_trade_asset(symbol.lower()), (kind, symbol))
