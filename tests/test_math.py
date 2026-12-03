"""Unit tests for fees, portfolio math, quote rules, and paper fills."""

from __future__ import annotations

import unittest
from datetime import datetime, timezone
from decimal import Decimal

from bot.accounting import Portfolio
from bot.books import touch
from bot.engine import winner_from_clob_market, winner_from_gamma_market, winner_from_payouts
from bot.execution import PaperBroker
from bot.fees import fallback_taker_fee_rate, taker_fee_usdc
from bot.strategy import SideBook, in_entry_window, plan_quotes


class FeeTests(unittest.TestCase):
    def test_railway_log_example(self) -> None:
        # 25.6 shares at 25¢, rate 0.07 → $0.336, the figure in the Railway logs.
        self.assertEqual(taker_fee_usdc("25.6", "0.25", "0.07"), Decimal("0.336"))
        # 100 shares at 10¢, rate 0.07: 100 * 0.07 * 0.10 * 0.90 = 0.63
        self.assertEqual(taker_fee_usdc(100, "0.10", "0.07"), Decimal("0.63"))

    def test_peak_of_the_curve(self) -> None:
        # 100 shares at 50¢: 100 * 0.07 * 0.25 = 1.75
        self.assertEqual(taker_fee_usdc(100, "0.50", "0.07"), Decimal("1.75"))

    def test_half_up_and_sub_minimum(self) -> None:
        # 0.00002 * 1 * 0.5 * 0.5 = 0.000005 -> 0.00001
        self.assertEqual(taker_fee_usdc("0.00002", "0.50", "1"), Decimal("0.00001"))
        # 0.000016 * 0.25 = 0.000004 -> 0
        self.assertEqual(taker_fee_usdc("0.000016", "0.50", "1"), Decimal("0"))

    def test_maker_and_edges_are_free(self) -> None:
        self.assertEqual(taker_fee_usdc(100, "0.40", 0), Decimal("0"))
        self.assertEqual(taker_fee_usdc(100, "0", "0.07"), Decimal("0"))
        self.assertEqual(taker_fee_usdc(100, "1", "0.07"), Decimal("0"))

    def test_schedule_switch(self) -> None:
        before = datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc)
        after = datetime(2026, 11, 21, 0, 0, tzinfo=timezone.utc)
        self.assertEqual(fallback_taker_fee_rate("BTC", "5m", before), Decimal("0.07"))
        self.assertEqual(fallback_taker_fee_rate("ETH", "5m", before), Decimal("0.07"))
        self.assertEqual(fallback_taker_fee_rate("BTC", "5m", after), Decimal("0.05"))
        self.assertEqual(fallback_taker_fee_rate("BTC", "15m", after), Decimal("0.05"))
        self.assertEqual(fallback_taker_fee_rate("ETH", "5m", after), Decimal("0.01"))
        self.assertEqual(fallback_taker_fee_rate("BTC", "4h", after), Decimal("0.01"))


class AccountingTests(unittest.TestCase):
    def test_buy_lock_merge_and_redeem_identity(self) -> None:
        port = Portfolio(initial_cash=Decimal("1000"), cash=Decimal("1000"))
        self.assertTrue(port.lock("o1", Decimal("4")))
        self.assertEqual(port.equity({}), Decimal("1000"))
        self.assertEqual(port.cash, Decimal("996"))
        port.buy_fill(
            slug="btc-updown-5m-1", condition_id="c", asset="BTC", timeframe="5m",
            outcome="Up", shares=Decimal("10"), price=Decimal("0.40"), fee=Decimal("0"),
            order_id="o1",
        )
        # Mark equals entry: equity unchanged, fee was zero.
        marks = {("btc-updown-5m-1", "Up"): Decimal("0.40")}
        self.assertEqual(port.equity(marks), Decimal("1000"))
        self.assertEqual(port.unrealized(marks), Decimal("0"))
        # Price up 10¢: ten shares gain $1, still unrealized.
        marks = {("btc-updown-5m-1", "Up"): Decimal("0.50")}
        self.assertEqual(port.unrealized(marks), Decimal("1"))

        port.buy_fill(
            slug="btc-updown-5m-1", condition_id="c", asset="BTC", timeframe="5m",
            outcome="Down", shares=Decimal("10"), price=Decimal("0.50"), fee=Decimal("0.01"),
        )
        # Pair cost 0.40+0.50 = 0.90, fee 0.01. Merge returns $1 per pair.
        pnl = port.merge("btc-updown-5m-1", Decimal("10"))
        self.assertEqual(pnl, Decimal("0.99"))
        self.assertEqual(port.realized, Decimal("0.99"))
        self.assertEqual(port.fees_paid, Decimal("0.01"))
        self.assertEqual(port.equity({}), Decimal("1000.99"))
        self.assertEqual(port.cash, Decimal("1000.99"))

    def test_redeem_winner_and_loser(self) -> None:
        port = Portfolio(initial_cash=Decimal("100"), cash=Decimal("100"))
        port.buy_fill(
            slug="m", condition_id="c", asset="BTC", timeframe="5m",
            outcome="Up", shares=Decimal("10"), price=Decimal("0.60"), fee=Decimal("0"),
        )
        port.buy_fill(
            slug="m", condition_id="c", asset="BTC", timeframe="5m",
            outcome="Down", shares=Decimal("4"), price=Decimal("0.20"), fee=Decimal("0"),
        )
        # Merge 4 pairs: cost removed 4*0.60 + 4*0.20 = 3.20, payout 4, pnl 0.80
        self.assertEqual(port.merge("m", Decimal("4")), Decimal("0.80"))
        # Up leftover 6 shares, cost 6*0.60 = 3.60. Winner Up pays 6.
        pnl = port.redeem("m", "Up")
        self.assertEqual(pnl, Decimal("2.40"))
        self.assertEqual(port.realized, Decimal("3.20"))
        self.assertEqual(port.cash, Decimal("100") - Decimal("6") - Decimal("0.8") + Decimal("4") + Decimal("6"))
        self.assertEqual(port.equity({}), port.initial_cash + port.realized)

    def test_redeem_loser_keeps_the_loss(self) -> None:
        port = Portfolio(initial_cash=Decimal("50"), cash=Decimal("50"))
        port.buy_fill(
            slug="m", condition_id="c", asset="BTC", timeframe="5m",
            outcome="Up", shares=Decimal("10"), price=Decimal("0.70"), fee=Decimal("0.02"),
        )
        pnl = port.redeem("m", "Down")
        self.assertEqual(pnl, Decimal("-7.02"))
        self.assertEqual(port.cash, Decimal("50") - Decimal("7") - Decimal("0.02"))
        self.assertEqual(port.equity({}), Decimal("42.98"))

    def test_rebates_are_separate_lines_and_do_not_invent_themselves(self) -> None:
        port = Portfolio(initial_cash=Decimal("100"), cash=Decimal("100"))
        self.assertEqual(port.maker_rebates, Decimal("0"))
        port.credit_income("maker_rebate", Decimal("1.25"))
        port.credit_income("taker_rebate", Decimal("0.40"))
        port.credit_income("reward", Decimal("0.10"))
        self.assertEqual(port.maker_rebates, Decimal("1.25"))
        self.assertEqual(port.taker_rebates, Decimal("0.40"))
        self.assertEqual(port.liquidity_rewards, Decimal("0.10"))
        self.assertEqual(port.cash, Decimal("101.75"))
        self.assertEqual(port.realized, Decimal("1.75"))
        again = Portfolio.from_dict(port.to_dict())
        self.assertEqual(again.maker_rebates, Decimal("1.25"))

    def test_cannot_buy_without_cash_or_merge_one_side(self) -> None:
        port = Portfolio(initial_cash=Decimal("1"), cash=Decimal("1"))
        with self.assertRaises(ValueError):
            port.buy_fill(
                slug="m", condition_id="c", asset="BTC", timeframe="5m",
                outcome="Up", shares=Decimal("10"), price=Decimal("0.40"), fee=Decimal("0"),
            )
        port = Portfolio(initial_cash=Decimal("100"), cash=Decimal("100"))
        port.buy_fill(
            slug="m", condition_id="c", asset="BTC", timeframe="5m",
            outcome="Up", shares=Decimal("5"), price=Decimal("0.40"), fee=Decimal("0"),
        )
        with self.assertRaises(ValueError):
            port.merge("m", Decimal("5"))

    def test_partial_fill_uses_only_the_filled_size(self) -> None:
        port = Portfolio(initial_cash=Decimal("100"), cash=Decimal("100"))
        self.assertTrue(port.lock("o", Decimal("8")))  # 20 shares at 0.40
        port.buy_fill(
            slug="m", condition_id="c", asset="BTC", timeframe="5m",
            outcome="Up", shares=Decimal("5"), price=Decimal("0.40"), fee=Decimal("0"),
            order_id="o",
        )
        self.assertEqual(port.locks["o"], Decimal("6"))
        self.assertEqual(port.markets["m"].lot("Up").shares, Decimal("5"))
        self.assertEqual(port.equity({("m", "Up"): Decimal("0.40")}), Decimal("100"))

    def test_day_rolls_without_changing_equity(self) -> None:
        port = Portfolio(initial_cash=Decimal("100"), cash=Decimal("100"))
        port.day_key = "2026-11-19"
        port.day_baseline = Decimal("90")
        port.roll_day(Decimal("100"), now=datetime(2026, 11, 20, tzinfo=timezone.utc))
        self.assertEqual(port.day_key, "2026-11-20")
        self.assertEqual(port.day_pnl(Decimal("100")), Decimal("0"))

    def test_roundtrip_state(self) -> None:
        port = Portfolio(initial_cash=Decimal("80"), cash=Decimal("80"))
        port.buy_fill(
            slug="m", condition_id="c", asset="BTC", timeframe="5m",
            outcome="Down", shares=Decimal("3"), price=Decimal("0.25"), fee=Decimal("0"),
        )
        again = Portfolio.from_dict(port.to_dict())
        self.assertEqual(again.cash, port.cash)
        self.assertEqual(again.markets["m"].lot("Down").shares, Decimal("3"))


class StrategyTests(unittest.TestCase):
    def _quote(self, up: str, down: str, **kw):
        sides = [
            SideBook("Up", Decimal(up), Decimal(up) + Decimal("0.01"), Decimal("100")),
            SideBook("Down", Decimal(down), Decimal(down) + Decimal("0.01"), Decimal("100")),
        ]
        args = dict(
            tick=Decimal("0.01"), min_shares=Decimal("5"), share_step=Decimal("0.01"),
            clip_usd=Decimal("16"), window_spent=Decimal("0"), window_cap=Decimal("140"),
            side_spent={}, free_cash=Decimal("500"), total_exposure=Decimal("0"),
            exposure_cap=Decimal("420"),
        )
        args.update(kw)
        return plan_quotes(sides, **args)

    def test_pair_sum_hedge_accepts_97_cents(self) -> None:
        import os
        from bot.config import BotConfig
        os.environ["PAIR_SUM_HEDGE"] = "0.97"
        try:
            self.assertEqual(BotConfig.from_env().pair_sum_hedge, 0.97)
        finally:
            os.environ.pop("PAIR_SUM_HEDGE", None)
        os.environ["PAIR_SUM_HEDGE"] = "0.50"
        try:
            self.assertEqual(BotConfig.from_env().pair_sum_hedge, 0.90)
        finally:
            os.environ.pop("PAIR_SUM_HEDGE", None)

    def test_opens_only_on_the_favourite_between_55_and_90(self) -> None:
        quotes = self._quote("0.70", "0.30")
        self.assertTrue(quotes)
        self.assertTrue(all(q.outcome == "Up" for q in quotes))
        self.assertTrue(all(Decimal("0.55") <= q.price <= Decimal("0.95") for q in quotes))
        self.assertEqual(self._quote("0.50", "0.20"), [])
        self.assertEqual(self._quote("0.96", "0.20"), [])
        favourite = [q for q in self._quote("0.70", "0.20") if q.outcome == "Up"]
        self.assertEqual(len(favourite), 6)
        self.assertTrue(all(q.shares == Decimal("10") for q in favourite))
        prices = sorted((q.price for q in favourite), reverse=True)
        self.assertEqual(prices[0] - prices[1], Decimal("0.01"))

    def test_shades_or_drops_when_touches_sum_over_99_cents(self) -> None:
        quotes = self._quote("0.60", "0.60")
        if not quotes:
            return
        by = {}
        for q in quotes:
            by[q.outcome] = max(by.get(q.outcome, q.price), q.price)
        if len(by) == 2:
            self.assertLessEqual(by["Up"] + by["Down"], Decimal("0.99"))

    def test_keeps_a_single_side_when_the_other_cannot_fit(self) -> None:
        # 80¢ can open. 30¢ cannot, until it is the hedge for a leg we hold.
        quotes = self._quote("0.30", "0.80")
        outcomes = {q.outcome for q in quotes}
        self.assertEqual(outcomes, {"Down"})
        self.assertTrue(all(Decimal("0.55") <= q.price <= Decimal("0.80") for q in quotes))

    def test_ladder_has_more_than_one_price(self) -> None:
        quotes = [q for q in self._quote("0.70", "0.20") if q.outcome == "Up"]
        self.assertGreaterEqual(len({q.price for q in quotes}), 2)

    def test_respects_cash_and_min_size(self) -> None:
        self.assertEqual(self._quote("0.62", "0.30", free_cash=Decimal("0.2")), [])

    def test_does_not_lock_a_pair_above_the_hedge_cap(self) -> None:
        # Down is already 0.70. Up at 0.40 would make 1.10, and 0.40 is more
        # than 5¢ above the 1.03 cap, so the Up bid is dropped.
        quotes = self._quote(
            "0.55", "0.20",
            held_avg={"Down": Decimal("0.70")},
            held_shares={"Down": Decimal("20")},
        )
        self.assertTrue(all(q.outcome != "Up" for q in quotes))

    def test_partial_fill_updates_the_average_used_for_the_cap(self) -> None:
        from bot.strategy import projected_avg
        avg = projected_avg(Decimal("10"), Decimal("0.60"), Decimal("10"), Decimal("0.40"))
        self.assertEqual(avg, Decimal("0.50"))
        # Up is already held at 0.50, so the hedge cap is $1.03. Down at 0.10 fits.
        # Down at 0.54 would make 1.04 and is refused.
        quotes = self._quote(
            "0.50", "0.10",
            held_avg={"Up": avg},
            held_shares={"Up": Decimal("20")},
        )
        self.assertTrue(any(q.outcome == "Down" for q in quotes))

    def test_hedge_defaults_to_a_dollar_and_can_be_opened_to_103(self) -> None:
        fresh = self._quote("0.60", "0.42")
        if fresh:
            tops = {}
            for q in fresh:
                tops[q.outcome] = max(tops.get(q.outcome, q.price), q.price)
            if len(tops) == 2:
                self.assertLessEqual(tops["Up"] + tops["Down"], Decimal("0.99"))
        # Default hedge is $1.00. A 42¢ touch against a 60¢ holding is shaded
        # down to 40¢, not filled at 42¢.
        hedged = self._quote(
            "0.60", "0.42",
            held_avg={"Up": Decimal("0.60")},
            held_shares={"Up": Decimal("12")},
        )
        down = [q for q in hedged if q.outcome == "Down"]
        self.assertTrue(down)
        self.assertLessEqual(max(q.price for q in down), Decimal("0.40"))
        opened = self._quote(
            "0.60", "0.42",
            held_avg={"Up": Decimal("0.60")},
            held_shares={"Up": Decimal("12")},
            hedge_cap=Decimal("1.03"),
        )
        down = [q for q in opened if q.outcome == "Down"]
        self.assertTrue(down)
        self.assertGreaterEqual(max(q.price for q in down), Decimal("0.42"))
        self.assertLessEqual(max(q.price for q in down) + Decimal("0.60"), Decimal("1.03"))

    def test_hedge_is_sized_to_the_shares_already_held(self) -> None:
        quotes = self._quote(
            "0.40", "0.55",
            held_avg={"Up": Decimal("0.40")},
            held_shares={"Up": Decimal("12")},
        )
        down = [q for q in quotes if q.outcome == "Down"]
        self.assertTrue(down)
        total = sum((q.shares for q in down), Decimal(0))
        self.assertGreaterEqual(total, Decimal("10"))
        self.assertLessEqual(total, Decimal("12"))
        self.assertTrue(all(q.price <= Decimal("0.60") for q in down))

    def test_hedge_stays_under_97_minus_the_filled_average(self) -> None:
        quotes = self._quote(
            "0.96", "0.40",
            held_avg={"Up": Decimal("0.70")},
            held_shares={"Up": Decimal("12")},
            hedge_cap=Decimal("0.97"),
        )
        down = [q for q in quotes if q.outcome == "Down"]
        self.assertTrue(down)
        self.assertTrue(all(q.price <= Decimal("0.97") - Decimal("0.70") for q in down))

    def test_filled_side_is_not_averaged_outside_55_to_90(self) -> None:
        held = dict(held_avg={"Up": Decimal("0.70")}, held_shares={"Up": Decimal("12")}, hedge_cap=Decimal("0.97"))
        faded = self._quote("0.50", "0.20", **held)
        self.assertTrue(all(q.outcome != "Up" for q in faded))
        rich = self._quote("0.96", "0.20", **held)
        self.assertTrue(all(q.outcome != "Up" for q in rich))
        still = self._quote("0.72", "0.20", **held)
        self.assertTrue(any(q.outcome == "Up" for q in still))
        capped = self._quote(
            "0.72", "0.20",
            window_cap=Decimal("80"), window_spent=Decimal("80"),
            **held,
        )
        # Market budget used up: no more Up, but the pair may still be closed
        # (Down at 20¢ makes 12 pairs worth $1 each — it only lowers the risk).
        self.assertTrue(all(q.outcome == "Down" for q in capped))
        self.assertTrue(capped and sum(q.shares for q in capped) <= Decimal("12"))
        self.assertTrue(all(Decimal("0.70") + q.price <= Decimal("0.97") for q in capped))
        broke = self._quote(
            "0.72", "0.20",
            window_cap=Decimal("80"), window_spent=Decimal("80"), free_cash=Decimal("0"),
            **held,
        )
        self.assertEqual(broke, [], "no free cash, no orders")

    def test_four_hour_windows_follow_us_eastern(self) -> None:
        from bot.engine import _window_bases
        # 4:00–8:00 AM ET on 20 Nov 2026, which is not on the UTC 4h grid.
        bases = _window_bases("4h", 14400, 1795165200 + 100)
        self.assertIn(1795165200, bases)
        self.assertIn(1795176000, _window_bases("1h", 3600, 1795176000 + 10))

    def test_trade_query_busts_the_cache_on_every_page(self) -> None:
        from bot.engine import _trade_query
        first = _trade_query("0xabc", None, 111, taker_only=False)
        second = _trade_query("0xabc", "cursor-1", 222, taker_only=True)
        self.assertEqual(first["_"], "111")
        self.assertEqual(second["_"], "222")
        self.assertEqual(second["cursor"], "cursor-1")
        self.assertNotIn("cursor", first)
        self.assertEqual(first["taker_only"], "false")
        self.assertEqual(second["taker_only"], "true")

    def test_print_keys_keep_twins_and_repeat_fetches(self) -> None:
        from bot.engine import _enumerate_prints
        row = {
            "transaction_hash": "0x647821", "proxy_wallet": "0xabc", "side": "BUY",
            "size": "5.0", "price": "0.68", "outcome": "Down",
            "timestamp": 1795259548, "token_id": "t",
        }
        twin = dict(row)
        keys = [key for key, _row in _enumerate_prints([row, twin])]
        self.assertEqual(len(keys), 2)
        self.assertNotEqual(keys[0], keys[1])
        again = [key for key, _row in _enumerate_prints([row, twin])]
        self.assertEqual(again, keys)

    def test_entry_window(self) -> None:
        self.assertFalse(in_entry_window(0.2, 200))
        self.assertTrue(in_entry_window(10, 60))
        self.assertTrue(in_entry_window(240, 40))
        self.assertFalse(in_entry_window(290, 2))


class BookTests(unittest.TestCase):
    def test_touch_uses_best_prices_not_list_order(self) -> None:
        bid, ask, size = touch(
            [{"price": "0.40", "size": "5"}, {"price": "0.45", "size": "8"}],
            [{"price": "0.60", "size": "3"}, {"price": "0.55", "size": "4"}],
        )
        self.assertEqual(bid, Decimal("0.45"))
        self.assertEqual(ask, Decimal("0.55"))
        self.assertEqual(size, Decimal("8"))

    def test_queue_then_print(self) -> None:
        from bot.books import apply_trade_print
        queue, got = apply_trade_print(
            queue_ahead=Decimal("100"), remaining=Decimal("10"), our_price=Decimal("0.40"),
            trade_price=Decimal("0.40"), trade_size=Decimal("30"), taker_side="BUY",
        )
        self.assertEqual(got, Decimal("0"))
        self.assertEqual(queue, Decimal("70"))
        _, got = apply_trade_print(
            queue_ahead=queue, remaining=Decimal("10"), our_price=Decimal("0.40"),
            trade_price=Decimal("0.40"), trade_size=Decimal("80"), taker_side="BUY",
        )
        self.assertEqual(got, Decimal("10"))
        # A maker SELL is an ask being lifted. It does not touch our bid.
        queue, got = apply_trade_print(
            queue_ahead=Decimal("0"), remaining=Decimal("10"), our_price=Decimal("0.40"),
            trade_price=Decimal("0.40"), trade_size=Decimal("50"), taker_side="SELL",
        )
        self.assertEqual(got, Decimal("0"))
        self.assertEqual(queue, Decimal("0"))
        _, got = apply_trade_print(
            queue_ahead=Decimal("0"), remaining=Decimal("10"), our_price=Decimal("0.40"),
            trade_price=Decimal("0.41"), trade_size=Decimal("50"), taker_side="SELL",
        )
        self.assertEqual(got, Decimal("0"))
        # A cheaper print traded somebody else's bid. It must not eat our queue.
        queue, got = apply_trade_print(
            queue_ahead=Decimal("13"), remaining=Decimal("12"), our_price=Decimal("0.57"),
            trade_price=Decimal("0.48"), trade_size=Decimal("14"), taker_side="SELL",
        )
        self.assertEqual(got, Decimal("0"))
        self.assertEqual(queue, Decimal("13"))
        # Half a 0.001 tick: 0.966 and 0.9660004 are one level, 0.965 is the next.
        _, got = apply_trade_print(
            queue_ahead=Decimal("0"), remaining=Decimal("5"), our_price=Decimal("0.966"),
            trade_price=Decimal("0.9660004"), trade_size=Decimal("3"), taker_side="BUY",
        )
        self.assertEqual(got, Decimal("3"))
        _, got = apply_trade_print(
            queue_ahead=Decimal("0"), remaining=Decimal("5"), our_price=Decimal("0.966"),
            trade_price=Decimal("0.965"), trade_size=Decimal("3"), taker_side="SELL",
        )
        self.assertEqual(got, Decimal("0"))

    def test_only_a_maker_buy_hits_our_bid(self) -> None:
        from bot.books import maker_buy_rows
        maker = {"transaction_hash": "0x1", "token_id": "t", "side": "BUY", "size": "10", "price": "0.67"}
        taker_buy = {"transaction_hash": "0x2", "token_id": "t", "side": "BUY", "size": "31", "price": "0.67"}
        maker_sell = {"transaction_hash": "0x3", "token_id": "t", "side": "SELL", "size": "53.78", "price": "0.67"}
        kept = maker_buy_rows([maker, taker_buy, maker_sell], [taker_buy])
        self.assertEqual(kept, [maker])

    def test_paper_broker_fills_only_on_a_sell_print(self) -> None:
        port = Portfolio(initial_cash=Decimal("1000"), cash=Decimal("1000"))
        broker = PaperBroker(port)
        refused = broker.place(
            outcome="Up", token_id="t", price=Decimal("0.50"), shares=Decimal("10"),
            best_ask=Decimal("0.50"), bid_size_at_price=Decimal("20"),
        )
        self.assertIsNone(refused)
        order_id = broker.place(
            outcome="Up", token_id="t", price=Decimal("0.40"), shares=Decimal("10"),
            best_ask=Decimal("0.41"), bid_size_at_price=Decimal("50"),
        )
        self.assertIsNotNone(order_id)
        self.assertEqual(port.cash, Decimal("996"))
        broker.orders[order_id].placed_at = 1000.4
        # A print stamped in the placement second is already in the queue snapshot.
        self.assertEqual(broker.on_trade("t", Decimal("0.40"), Decimal("100"), "BUY", trade_ts=1000), [])
        self.assertEqual(broker.orders[order_id].queue_ahead, Decimal("50"))
        # A maker SELL and a print below our price do not fill.
        self.assertEqual(broker.on_trade("t", Decimal("0.40"), Decimal("100"), "SELL", trade_ts=1001), [])
        self.assertEqual(broker.on_trade("t", Decimal("0.39"), Decimal("100"), "BUY", trade_ts=1001), [])
        self.assertEqual(broker.orders[order_id].queue_ahead, Decimal("50"))
        self.assertEqual(broker.on_trade("t", Decimal("0.40"), Decimal("20"), "BUY", trade_ts=1001), [])
        fills = broker.on_trade("t", Decimal("0.40"), Decimal("40"), "BUY", trade_ts=1001)
        self.assertEqual(len(fills), 1)
        self.assertEqual(fills[0].shares, Decimal("10"))
        self.assertEqual(fills[0].fee, Decimal("0"))
        self.assertEqual(fills[0].role, "MAKER")
        port.buy_fill(
            slug="m", condition_id="c", asset="BTC", timeframe="5m",
            outcome="Up", shares=fills[0].shares, price=fills[0].price, fee=fills[0].fee,
            order_id=order_id,
        )
        port.unlock(order_id)
        self.assertEqual(port.equity({("m", "Up"): Decimal("0.40")}), Decimal("1000"))
        self.assertEqual(port.markets["m"].lot("Up").shares, Decimal("10"))
        port.buy_fill(
            slug="eth-updown-1h-1", condition_id="e", asset="ETH", timeframe="1h",
            outcome="Down", shares=Decimal("5"), price=Decimal("0.20"), fee=Decimal("0"),
        )
        marks = {("m", "Up"): Decimal("0.40"), ("eth-updown-1h-1", "Down"): Decimal("0.25")}
        # 1000 - 4 - 1 = 995 cash, marks 4 + 1.25.
        self.assertEqual(port.equity(marks), Decimal("1000.25"))
        self.assertEqual(len(port.markets), 2)

    def test_a_failed_tape_fetch_does_not_seed_history(self) -> None:
        import asyncio
        import os
        import tempfile

        from bot.config import BotConfig
        from bot.engine import TradingEngine, Window

        cfg = BotConfig(db_path=os.path.join(tempfile.mkdtemp(), "t.db"), auto_start=False, bankroll_usd=100)
        cfg.tape_settle_s = 0
        engine = TradingEngine(cfg)
        engine._session = object()
        window = Window(
            slug="m", asset="BTC", timeframe="5m", condition_id="c",
            tokens={"Up": "t", "Down": "d"}, start_ts=0, end_ts=10**12,
            tick=Decimal("0.01"), min_shares=Decimal("5"),
            fee_rate=Decimal("0.07"), fee_exponent=Decimal("1"),
        )
        order_id = engine.paper.place(
            outcome="Up", token_id="t", price=Decimal("0.57"), shares=Decimal("12"),
            best_ask=Decimal("0.58"), bid_size_at_price=Decimal("0"),
        )
        window.orders["Up@0.57"] = order_id

        async def failed(_cid, _seen, *, taker_only, stop_older_than=None):
            return None

        engine._fetch_trade_pages = failed  # type: ignore[method-assign]
        asyncio.run(engine._paper_prints(window))
        self.assertFalse(window.prints_seeded)

        async def empty(_cid, _seen, *, taker_only, stop_older_than=None):
            return []

        engine._fetch_trade_pages = empty  # type: ignore[method-assign]
        asyncio.run(engine._paper_prints(window))
        self.assertTrue(window.prints_seeded)

        async def late_history(_cid, _seen, *, taker_only, stop_older_than=None):
            # The 11:20:06 cluster: sells below 0.57, timestamped before the order.
            if taker_only:
                return []
            return [
                {"transaction_hash": "a", "token_id": "t", "price": "0.51", "size": "1", "timestamp": 100, "side": "SELL"},
                {"transaction_hash": "b", "token_id": "t", "price": "0.47", "size": "2", "timestamp": 110, "side": "SELL"},
                {"transaction_hash": "c", "token_id": "t", "price": "0.48", "size": "5", "timestamp": 110, "side": "SELL"},
                {"transaction_hash": "d", "token_id": "t", "price": "0.48", "size": "14", "timestamp": 110, "side": "SELL"},
            ]

        engine.paper.orders[order_id].placed_at = 1000
        engine._fetch_trade_pages = late_history  # type: ignore[method-assign]
        self.assertEqual(asyncio.run(engine._paper_prints(window)), [])
        self.assertEqual(engine.paper.orders[order_id].remaining, Decimal("12"))

        async def real_print(_cid, _seen, *, taker_only, stop_older_than=None):
            if taker_only:
                return []
            return [
                {"transaction_hash": "e", "token_id": "t", "price": "0.57", "size": "20", "timestamp": 1000, "side": "BUY"},
            ]

        engine._fetch_trade_pages = real_print  # type: ignore[method-assign]
        fills = asyncio.run(engine._paper_prints(window))
        self.assertEqual(len(fills), 1)
        self.assertEqual(fills[0].shares, Decimal("12"))

    def test_a_maker_buy_print_fills_our_bid(self) -> None:
        import asyncio
        import os
        import tempfile

        from bot.config import BotConfig
        from bot.engine import TradingEngine, Window

        cfg = BotConfig(db_path=os.path.join(tempfile.mkdtemp(), "t.db"), auto_start=False, bankroll_usd=100)
        cfg.tape_settle_s = 0
        engine = TradingEngine(cfg)
        window = Window(
            slug="eth-updown-5m-1", asset="ETH", timeframe="5m", condition_id="c",
            tokens={"Up": "u", "Down": "t"}, start_ts=0, end_ts=10**12,
            tick=Decimal("0.01"), min_shares=Decimal("5"),
            fee_rate=Decimal("0.07"), fee_exponent=Decimal("1"),
        )
        order_id = engine.paper.place(
            outcome="Down", token_id="t", price=Decimal("0.83"), shares=Decimal("12"),
            best_ask=Decimal("0.84"), bid_size_at_price=Decimal("0"),
        )
        window.prints_seeded = True
        engine.paper.orders[order_id].placed_at = 1000

        async def maker_buy(_cid, _seen, *, taker_only, stop_older_than=None):
            if taker_only:
                return []
            return [
                {"transaction_hash": "m", "token_id": "t", "price": "0.83", "size": "146.95", "timestamp": 1000, "side": "BUY"},
                {"transaction_hash": "m", "token_id": "t", "price": "0.83", "size": "12", "timestamp": 1000, "side": "SELL"},
            ]

        engine._fetch_trade_pages = maker_buy  # type: ignore[method-assign]
        fills = asyncio.run(engine._paper_prints(window))
        self.assertEqual(len(fills), 1)
        self.assertEqual(fills[0].shares, Decimal("12"))
        self.assertEqual(engine.paper.orders.get(order_id), None)

    def test_taker_buy_and_maker_sell_do_not_fill(self) -> None:
        import asyncio
        import os
        import tempfile

        from bot.config import BotConfig
        from bot.engine import TradingEngine, Window

        cfg = BotConfig(db_path=os.path.join(tempfile.mkdtemp(), "t.db"), auto_start=False, bankroll_usd=1000)
        cfg.tape_settle_s = 0
        engine = TradingEngine(cfg)
        window = Window(
            slug="btc-updown-5m-1", asset="BTC", timeframe="5m", condition_id="c",
            tokens={"Up": "u", "Down": "t"}, start_ts=0, end_ts=10**12,
            tick=Decimal("0.01"), min_shares=Decimal("5"),
            fee_rate=Decimal("0.07"), fee_exponent=Decimal("1"),
        )
        order_id = engine.paper.place(
            outcome="Down", token_id="t", price=Decimal("0.67"), shares=Decimal("200"),
            best_ask=Decimal("0.68"), bid_size_at_price=Decimal("50"),
        )
        engine.paper.orders[order_id].placed_at = 1000.4
        window.prints_seeded = True
        window.orders["Down@0.67"] = order_id

        def row(tx: str, side: str, size: str) -> dict:
            return {
                "transaction_hash": tx, "token_id": "t", "asset": "t",
                "price": "0.67", "size": size, "timestamp": 1001, "side": side,
            }

        taker = row("0x8847f391", "BUY", "31")
        sold = row("0xed395b7c", "SELL", "53.78")

        async def ignored(_cid, _seen, *, taker_only, stop_older_than=None):
            return [taker] if taker_only else [taker, sold]

        engine._fetch_trade_pages = ignored  # type: ignore[method-assign]
        self.assertEqual(asyncio.run(engine._paper_prints(window)), [])
        self.assertEqual(engine.paper.orders[order_id].queue_ahead, Decimal("50"))
        self.assertEqual(engine.paper.orders[order_id].remaining, Decimal("200"))

        maker = row("0xmaker", "BUY", "10")

        async def hit(_cid, _seen, *, taker_only, stop_older_than=None):
            return [] if taker_only else [maker]

        engine._fetch_trade_pages = hit  # type: ignore[method-assign]
        fills = asyncio.run(engine._paper_prints(window))
        self.assertEqual(fills, [])
        self.assertEqual(engine.paper.orders[order_id].queue_ahead, Decimal("40"))

        finish = row("0xmaker2", "BUY", "50")

        async def through(_cid, _seen, *, taker_only, stop_older_than=None):
            return [] if taker_only else [finish]

        engine._fetch_trade_pages = through  # type: ignore[method-assign]
        fills = asyncio.run(engine._paper_prints(window))
        self.assertEqual(len(fills), 1)
        self.assertEqual(fills[0].shares, Decimal("10"))
        self.assertEqual(engine.paper.orders[order_id].queue_ahead, Decimal("0"))
        self.assertEqual(engine.paper.orders[order_id].remaining, Decimal("190"))

        async def taker_down(_cid, _seen, *, taker_only, stop_older_than=None):
            return None if taker_only else [row("0xlate", "BUY", "100")]

        engine._fetch_trade_pages = taker_down  # type: ignore[method-assign]
        self.assertEqual(asyncio.run(engine._paper_prints(window)), [])
        self.assertEqual(engine.paper.orders[order_id].remaining, Decimal("190"))
        self.assertEqual(engine.paper.orders[order_id].queue_ahead, Decimal("0"))

    def test_a_late_taker_row_does_not_fill(self) -> None:
        import asyncio
        import os
        import tempfile

        import bot.engine as engine_mod
        from bot.config import BotConfig
        from bot.engine import TradingEngine, Window

        cfg = BotConfig(db_path=os.path.join(tempfile.mkdtemp(), "t.db"), auto_start=False, bankroll_usd=100)
        self.assertEqual(cfg.tape_settle_s, 6)
        engine = TradingEngine(cfg)
        window = Window(
            slug="btc-updown-5m-1", asset="BTC", timeframe="5m", condition_id="c",
            tokens={"Up": "t", "Down": "d"}, start_ts=0, end_ts=10**12,
            tick=Decimal("0.01"), min_shares=Decimal("5"),
            fee_rate=Decimal("0.07"), fee_exponent=Decimal("1"),
        )
        order_id = engine.paper.place(
            outcome="Up", token_id="t", price=Decimal("0.74"), shares=Decimal("10"),
            best_ask=Decimal("0.75"), bid_size_at_price=Decimal("0"),
        )
        engine.paper.orders[order_id].placed_at = 1000
        window.prints_seeded = True
        row = {
            "transaction_hash": "0x254a5807", "token_id": "t", "asset": "t",
            "price": "0.74", "size": "1.35135", "timestamp": 1001, "side": "BUY",
        }
        tapes = {"taker": []}

        async def pages(_cid, _seen, *, taker_only, stop_older_than=None):
            return list(tapes["taker"]) if taker_only else [row]

        engine._fetch_trade_pages = pages  # type: ignore[method-assign]
        clock = {"now": 5_000.0}
        original = engine_mod.time.time
        engine_mod.time.time = lambda: clock["now"]
        try:
            self.assertEqual(asyncio.run(engine._paper_prints(window)), [])
            self.assertEqual(len(window.pending), 1)
            self.assertEqual(window.seen_prints, set())
            clock["now"] = 5_003.0
            tapes["taker"] = [row]
            self.assertEqual(asyncio.run(engine._paper_prints(window)), [])
            self.assertEqual(window.seen_prints, set())
            self.assertEqual(engine.paper.orders[order_id].remaining, Decimal("10"))
            clock["now"] = 5_006.0
            fills = asyncio.run(engine._paper_prints(window))
        finally:
            engine_mod.time.time = original
        self.assertEqual(fills, [])
        self.assertEqual(engine.paper.orders[order_id].remaining, Decimal("10"))
        self.assertEqual(engine.paper.orders[order_id].queue_ahead, Decimal("0"))
        self.assertEqual(window.pending, {})
        self.assertEqual(len(window.seen_prints), 1)

    def test_a_ghost_fills_only_while_it_was_resting(self) -> None:
        port = Portfolio(initial_cash=Decimal("100"), cash=Decimal("100"))
        broker = PaperBroker(port)
        order_id = broker.place(
            outcome="Up", token_id="t", price=Decimal("0.69"), shares=Decimal("10"),
            best_ask=Decimal("0.70"), bid_size_at_price=Decimal("0"),
        )
        broker.orders[order_id].placed_at = 1000.2
        locked = port.locks[order_id]
        broker.cancel(order_id)
        self.assertNotIn(order_id, broker.orders)
        self.assertIn(order_id, broker.ghosts)
        self.assertEqual(port.locks[order_id], locked)
        broker.ghosts[order_id].cancel_ts = 1005.8
        # The placement second and the second after the cancel do not count.
        self.assertEqual(broker.on_trade("t", Decimal("0.69"), Decimal("4"), "BUY", trade_ts=1000), [])
        self.assertEqual(broker.on_trade("t", Decimal("0.69"), Decimal("4"), "BUY", trade_ts=1006), [])
        self.assertEqual(broker.ghosts[order_id].remaining, Decimal("10"))
        fills = broker.on_trade("t", Decimal("0.69"), Decimal("128"), "BUY", trade_ts=1003)
        self.assertEqual(len(fills), 1)
        self.assertEqual(fills[0].shares, Decimal("10"))
        self.assertNotIn(order_id, broker.ghosts)
        # A partial ghost keeps the lock until the hold expires.
        order_id = broker.place(
            outcome="Up", token_id="t", price=Decimal("0.69"), shares=Decimal("10"),
            best_ask=Decimal("0.70"), bid_size_at_price=Decimal("20"),
        )
        broker.orders[order_id].placed_at = 2000.2
        broker.cancel(order_id)
        broker.ghosts[order_id].cancel_ts = 3000.0
        self.assertEqual(
            broker.on_trade("t", Decimal("0.69"), Decimal("5"), "BUY", trade_ts=2001), [],
        )
        self.assertEqual(broker.ghosts[order_id].queue_ahead, Decimal("15"))
        # settle+4 is not enough on its own, and a settled print at the cancel
        # second has not moved the tape past floor(cancel_ts).
        self.assertEqual(
            broker.release_expired_ghosts(3000 + 6 + 4, 6, settled_tape_ts=3000), [],
        )
        self.assertEqual(broker.release_expired_ghosts(3000 + 59.9, 6), [])
        self.assertIn(order_id, port.locks)
        released = broker.release_expired_ghosts(3000 + 60, 6)
        self.assertEqual(released, [order_id])
        self.assertNotIn(order_id, port.locks)
        self.assertNotIn(order_id, broker.ghosts)
        # Once a settled print is strictly after the cancel second, the
        # shorter hold is enough.
        order_id = broker.place(
            outcome="Up", token_id="t", price=Decimal("0.69"), shares=Decimal("10"),
            best_ask=Decimal("0.70"), bid_size_at_price=Decimal("0"),
        )
        broker.cancel(order_id)
        broker.ghosts[order_id].cancel_ts = 4000.0
        self.assertEqual(
            broker.release_expired_ghosts(4010, 6, settled_tape_ts=4000, token_ids={"t"}), [],
        )
        self.assertEqual(
            broker.release_expired_ghosts(4010, 6, settled_tape_ts=4001, token_ids={"t"}),
            [order_id],
        )

    def test_a_print_first_seen_8s_after_cancel_fills_the_ghost(self) -> None:
        import asyncio
        import os
        import tempfile

        import bot.engine as engine_mod
        from bot.config import BotConfig
        from bot.engine import TradingEngine, Window

        cfg = BotConfig(db_path=os.path.join(tempfile.mkdtemp(), "t.db"), auto_start=False, bankroll_usd=100)
        engine = TradingEngine(cfg)
        window = Window(
            slug="btc-updown-5m-1", asset="BTC", timeframe="5m", condition_id="c",
            tokens={"Up": "u", "Down": "t"}, start_ts=0, end_ts=10**12,
            tick=Decimal("0.01"), min_shares=Decimal("5"),
            fee_rate=Decimal("0.07"), fee_exponent=Decimal("1"),
        )
        order_id = engine.paper.place(
            outcome="Down", token_id="t", price=Decimal("0.75"), shares=Decimal("20"),
            best_ask=Decimal("0.76"), bid_size_at_price=Decimal("65"),
        )
        engine.paper.orders[order_id].placed_at = 9000.0
        engine.paper.cancel(order_id)
        engine.paper.ghosts[order_id].cancel_ts = 10_000.0
        window.prints_seeded = True
        row = {
            "transaction_hash": "0xlate", "token_id": "t", "asset": "t",
            "price": "0.75", "size": "79", "timestamp": 10_000, "side": "BUY",
        }

        async def pages(_cid, _seen, *, taker_only, stop_older_than=None):
            return [] if taker_only else [row]

        engine._fetch_trade_pages = pages  # type: ignore[method-assign]
        clock = {"now": 10_008.0}
        original = engine_mod.time.time
        engine_mod.time.time = lambda: clock["now"]
        try:
            self.assertEqual(asyncio.run(engine._paper_prints(window)), [])
            self.assertIn(order_id, engine.paper.ghosts)
            # The old hold (cancel + 6 + 4) would have dropped it here.
            self.assertEqual(
                engine.paper.release_expired_ghosts(
                    10_010.0, 6,
                    settled_tape_ts=window.settled_tape_ts or None,
                    token_ids=set(window.tokens.values()),
                ),
                [],
            )
            clock["now"] = 10_014.0
            fills = asyncio.run(engine._paper_prints(window))
        finally:
            engine_mod.time.time = original
        self.assertEqual(len(fills), 1)
        self.assertEqual(fills[0].shares, Decimal("14"))
        self.assertEqual(engine.paper.ghosts[order_id].remaining, Decimal("6"))
        self.assertEqual(engine.paper.ghosts[order_id].queue_ahead, Decimal("0"))

    def test_taker_paging_stops_once_older_than_the_oldest_unseen(self) -> None:
        import asyncio
        import os
        import tempfile

        from bot.config import BotConfig
        from bot.engine import TradingEngine

        class _Resp:
            def __init__(self, payload: dict) -> None:
                self.status = 200
                self.payload = payload

            async def __aenter__(self) -> "_Resp":
                return self

            async def __aexit__(self, *_exc) -> bool:
                return False

            async def json(self, content_type=None) -> dict:
                return self.payload

        class _Session:
            def __init__(self, pages: list[dict]) -> None:
                self.pages = list(pages)
                self.calls: list[dict] = []

            def get(self, _url: str, params: dict | None = None) -> _Resp:
                self.calls.append(dict(params or {}))
                return _Resp(self.pages.pop(0))

        def row(tx: str, ts: int) -> dict:
            return {
                "transaction_hash": tx, "token_id": "t", "price": "0.50",
                "size": "1", "timestamp": ts, "side": "BUY",
            }

        def page(rows: list[dict], cursor: str | None, more: bool) -> dict:
            return {"data": rows, "pagination": {"has_more": more, "next_cursor": cursor}}

        pages = [
            page([row("a", 120), row("b", 110)], "c1", True),
            page([row("c", 100), row("d", 99)], "c2", True),
            page([row("e", 80)], None, False),
        ]
        session = _Session(pages)
        cfg = BotConfig(db_path=os.path.join(tempfile.mkdtemp(), "t.db"), auto_start=False, bankroll_usd=100)
        engine = TradingEngine(cfg)
        engine._session = session
        rows = asyncio.run(engine._fetch_trade_pages(
            "cid", set(), taker_only=True, stop_older_than=100,
        ))
        self.assertEqual(len(session.calls), 2)
        self.assertEqual([row["transaction_hash"] for row in rows], ["a", "b", "c", "d"])
        self.assertTrue(all(call["taker_only"] == "true" and "_" in call for call in session.calls))


class ResolutionTests(unittest.TestCase):
    KNOWN = {"Up", "Down"}

    def test_payout_base_units(self) -> None:
        # 1_000_000 means $1 per share on outcome 0, not a million dollars.
        self.assertEqual(winner_from_payouts([1_000_000, 0], ["Up", "Down"]), "Up")
        self.assertEqual(winner_from_payouts([0, 1_000_000], ["Up", "Down"]), "Down")
        self.assertIsNone(winner_from_payouts([0, 0], ["Up", "Down"]))

    def test_data_api_resolved_row_is_not_a_settlement(self) -> None:
        # The row that booked btc-updown-5m-1795171200 while Gamma was still open.
        early = {
            "status": "resolved",
            "resolution_source": "reported",
            "payouts": [1_000_000, 0],
            "resolved_at": "2026-11-20T10:45:19Z",
        }
        self.assertIsNone(winner_from_clob_market(early, self.KNOWN))
        self.assertIsNone(winner_from_gamma_market(early, self.KNOWN))

    def test_gamma_mid_prices_wait(self) -> None:
        market = {
            "closed": False,
            "umaResolutionStatus": None,
            "outcomes": '["Up","Down"]',
            "outcomePrices": '["0.395","0.605"]',
        }
        self.assertIsNone(winner_from_gamma_market(market, self.KNOWN))
        market["outcomePrices"] = '["0.995","0.005"]'
        self.assertIsNone(winner_from_gamma_market(market, self.KNOWN))

    def test_gamma_official_close_names_the_winner(self) -> None:
        market = {
            "closed": True,
            "umaResolutionStatus": "resolved",
            "outcomes": ["Up", "Down"],
            "outcomePrices": ["1", "0"],
        }
        self.assertEqual(winner_from_gamma_market(market, self.KNOWN), "Up")
        market["closed"] = True
        market["umaResolutionStatus"] = None
        market["outcomePrices"] = ["1", "0"]
        self.assertIsNone(winner_from_gamma_market(market, self.KNOWN))

    def test_clob_needs_a_closed_market_and_one_winner(self) -> None:
        tokens = [
            {"outcome": "Up", "winner": True, "price": 1},
            {"outcome": "Down", "winner": False, "price": 0},
        ]
        self.assertIsNone(winner_from_clob_market({"closed": False, "tokens": tokens}, self.KNOWN))
        self.assertEqual(winner_from_clob_market({"closed": True, "tokens": tokens}, self.KNOWN), "Up")
        self.assertEqual(
            winner_from_clob_market(
                {"closed": True, "tokens": [{"outcome": "Up"}, {"outcome": "Down"}], "payoutNumerators": [0, 1_000_000]},
                self.KNOWN,
            ),
            "Down",
        )
        self.assertIsNone(
            winner_from_clob_market(
                {"closed": True, "tokens": [{"outcome": "Up"}, {"outcome": "Down"}], "payoutNumerators": [0, 0]},
                self.KNOWN,
            )
        )

    def test_unofficial_resolution_keeps_the_position_unrealized(self) -> None:
        import asyncio
        import os
        import tempfile

        from bot.config import BotConfig
        from bot.engine import TradingEngine, Window

        cfg = BotConfig(db_path=os.path.join(tempfile.mkdtemp(), "t.db"), auto_start=False, bankroll_usd=2750)
        engine = TradingEngine(cfg)
        engine._session = object()
        engine.portfolio.buy_fill(
            slug="btc-updown-5m-1795171200", condition_id="0xabc", asset="BTC", timeframe="5m",
            outcome="Up", shares=Decimal("12.2"), price=Decimal("0.306"), fee=Decimal("0"),
        )
        window = Window(
            slug="btc-updown-5m-1795171200", asset="BTC", timeframe="5m", condition_id="0xabc",
            tokens={"Up": "u", "Down": "d"}, start_ts=0, end_ts=1,
            tick=Decimal("0.01"), min_shares=Decimal("5"),
            fee_rate=Decimal("0.07"), fee_exponent=Decimal("1"),
        )

        async def no_winner(_window):
            return None

        engine._official_winner = no_winner  # type: ignore[method-assign]
        engine.marks[(window.slug, "Up")] = Decimal("0.40")
        asyncio.run(engine._resolve(window))
        lot = engine.portfolio.markets[window.slug].lot("Up")
        self.assertEqual(lot.shares, Decimal("12.2"))
        self.assertEqual(engine.portfolio.realized, Decimal("0"))
        self.assertFalse(window.resolved)
        self.assertEqual(engine.ledger.recent_resolutions("paper"), [])
        equity = engine.portfolio.equity(engine.marks)
        self.assertNotEqual(equity, engine.portfolio.initial_cash)

    def test_resolution_payout_is_not_the_pnl(self) -> None:
        import asyncio
        import os
        import tempfile

        from bot.config import BotConfig
        from bot.engine import TradingEngine, Window

        cfg = BotConfig(db_path=os.path.join(tempfile.mkdtemp(), "t.db"), auto_start=False, bankroll_usd=2750)
        engine = TradingEngine(cfg)
        engine._session = object()
        engine.portfolio.buy_fill(
            slug="btc-updown-5m-1795171200", condition_id="0xabc", asset="BTC", timeframe="5m",
            outcome="Up", shares=Decimal("12.2"), price=Decimal("0.306"), fee=Decimal("0"),
        )
        cost = engine.portfolio.markets["btc-updown-5m-1795171200"].lot("Up").cost
        window = Window(
            slug="btc-updown-5m-1795171200", asset="BTC", timeframe="5m", condition_id="0xabc",
            tokens={"Up": "u", "Down": "d"}, start_ts=0, end_ts=1,
            tick=Decimal("0.01"), min_shares=Decimal("5"),
            fee_rate=Decimal("0.07"), fee_exponent=Decimal("1"),
        )

        async def up(_window):
            return "Up"

        engine._official_winner = up  # type: ignore[method-assign]
        asyncio.run(engine._resolve(window))
        row = engine.ledger.recent_resolutions("paper")[0]
        self.assertEqual(row["winner"], "Up")
        self.assertEqual(Decimal(row["payout"]), Decimal("12.2"))
        self.assertEqual(Decimal(row["pnl"]), Decimal("12.2") - cost)
        self.assertNotEqual(row["payout"], row["pnl"])
        self.assertEqual(engine.portfolio.equity({}), engine.portfolio.initial_cash + engine.portfolio.realized)
        # The owner sees the profit (payout minus cost), not the payout.
        self.assertTrue(any("победил «Вверх» · +$8.47 ·" in line for line in engine.events))
        self.assertFalse(any("$12.2" in line for line in engine.events))


class PersistenceAndTelegramTests(unittest.TestCase):
    def test_boot_does_not_wipe_a_saved_ledger(self) -> None:
        import os
        import tempfile

        from bot.config import BotConfig
        from bot.engine import TradingEngine

        folder = tempfile.mkdtemp()
        path = os.path.join(folder, "polybot.db")
        os.environ["PAPER_RESET_ONCE"] = "true"
        os.environ["PAPER_RESET_ID"] = "wipe-me"
        try:
            cfg = BotConfig(db_path=path, auto_start=False, bankroll_usd=100)
            cfg.paper_reset_once = True
            cfg.paper_reset_id = "wipe-me"
            engine = TradingEngine(cfg)
            engine.portfolio.buy_fill(
                slug="m", condition_id="c", asset="BTC", timeframe="5m",
                outcome="Up", shares=Decimal("5"), price=Decimal("0.40"), fee=Decimal("0"),
            )
            engine._persist()
            again = TradingEngine(cfg)
            self.assertEqual(again.portfolio.markets["m"].lot("Up").shares, Decimal("5"))
            self.assertEqual(again.ledger.paper_history_reset_at(), engine.ledger.paper_history_reset_at())
        finally:
            os.environ.pop("PAPER_RESET_ONCE", None)
            os.environ.pop("PAPER_RESET_ID", None)

    def test_merge_refuses_a_pair_that_cost_a_dollar_or_more(self) -> None:
        import os
        import tempfile
        import asyncio

        from bot.config import BotConfig
        from bot.engine import TradingEngine, Window

        folder = tempfile.mkdtemp()
        cfg = BotConfig(db_path=os.path.join(folder, "t.db"), auto_start=False, bankroll_usd=100)
        engine = TradingEngine(cfg)
        engine.portfolio.buy_fill(
            slug="m", condition_id="c", asset="BTC", timeframe="5m",
            outcome="Up", shares=Decimal("10"), price=Decimal("0.60"), fee=Decimal("0"),
        )
        engine.portfolio.buy_fill(
            slug="m", condition_id="c", asset="BTC", timeframe="5m",
            outcome="Down", shares=Decimal("10"), price=Decimal("0.50"), fee=Decimal("0"),
        )
        window = Window(
            slug="m", asset="BTC", timeframe="5m", condition_id="c",
            tokens={"Up": "u", "Down": "d"}, start_ts=0, end_ts=10**12,
            tick=Decimal("0.01"), min_shares=Decimal("5"),
            fee_rate=Decimal("0.07"), fee_exponent=Decimal("1"),
        )
        cash = engine.portfolio.cash
        pnl = asyncio.run(engine._merge(window))
        self.assertEqual(pnl, Decimal("0"))
        self.assertEqual(engine.portfolio.cash, cash)

    def test_telegram_screens_survive_missing_keys(self) -> None:
        from bot import tg_views as v

        text, keyboard = v.portfolio({}, {})
        self.assertIn("Мой портфель", text)
        self.assertTrue(keyboard["inline_keyboard"])
        for text, _ in (v.statistics({}), v.health({}, {}, {}), v.bot_status({}, {}),
                        v.positions([], 0), v.history([], 0, "all", "d", 0, 8)):
            self.assertTrue(text)


if __name__ == "__main__":
    unittest.main()
