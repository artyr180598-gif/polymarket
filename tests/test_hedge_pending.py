"""Production 04.12 12:35: in a falling market each re-quote planned the same
missing hedge shares again while the cancelled hedge bids could still fill.
All of them filled: 117 Down against 35 Up, worst case 2.6× the market cap."""

from __future__ import annotations

import time
from decimal import Decimal as D

from bot.config import BotConfig
from bot.engine import TradingEngine, Window
from bot.strategy import SideBook, plan_quotes

SIDES = [SideBook("Up", D("0.36"), D("0.38"), D("50")), SideBook("Down", D("0.61"), D("0.63"), D("50"))]
COMMON = dict(tick=D("0.01"), min_shares=D("5"), share_step=D("0.01"), clip_usd=D("3"),
              window_cap=D("11.8"), free_cash=D("500"), total_exposure=D("12"), exposure_cap=D("94"),
              hedge_cap=D("1.0"), fair_up=D("0.35"), min_edge=D("0.03"), hedge_over_fair=D("0"),
              fair_move=D("0"), rung_shares=D("5"))


def _plan(pending=None):
    return plan_quotes(SIDES, window_spent=D("12"), side_spent={"Up": D("10"), "Down": D("2.3")},
                       held_avg={"Up": D("0.29"), "Down": D("0.46")},
                       held_shares={"Up": D("35"), "Down": D("5")}, pending_shares=pending, **COMMON)


def _downs(quotes):
    return sum((q.shares for q in quotes if q.outcome == "Down"), D(0))


def test_hedge_plans_only_the_missing_shares():
    assert D("0") < _downs(_plan()) <= D("30")


def test_cancelled_hedges_that_can_still_fill_are_not_planned_again():
    assert _downs(_plan({"Down": D("30")})) == 0, "30 already on their way: the market is full"
    assert _downs(_plan({"Down": D("20")})) <= D("10")
    assert _downs(_plan({"Up": D("30")})) > 0, "pending on the other side does not close pairs"


def test_engine_passes_cancelled_bids_per_side(tmp_path):
    engine = TradingEngine(BotConfig(db_path=str(tmp_path / "m.db"), strategy="maker_ladder", bankroll_usd=400))
    try:
        now = time.time()
        window = Window(slug="btc-updown-5m-1", asset="BTC", timeframe="5m", condition_id="c",
                        tokens={"Up": "tu", "Down": "td"}, start_ts=now - 100, end_ts=now + 200,
                        tick=D("0.01"), min_shares=D("5"), fee_rate=D("0"), fee_exponent=D("1"))
        a = engine.paper.place(outcome="Down", token_id="td", price=D("0.60"), shares=D("5"), best_ask=None, bid_size_at_price=D("0"))
        b = engine.paper.place(outcome="Down", token_id="td", price=D("0.59"), shares=D("7"), best_ask=None, bid_size_at_price=D("0"))
        c = engine.paper.place(outcome="Up", token_id="tu", price=D("0.30"), shares=D("5"), best_ask=None, bid_size_at_price=D("0"))
        engine.paper.place(outcome="Up", token_id="other", price=D("0.30"), shares=D("9"), best_ask=None, bid_size_at_price=D("0"))
        for oid in (a, b, c):
            engine.paper.cancel(oid)
        assert engine._ghost_shares(window) == {"Down": D("12"), "Up": D("5")}
    finally:
        engine.ledger.close()
