"""Capital limits, book quality guards and stale-event protection."""

from __future__ import annotations

import asyncio
from decimal import Decimal

from bot.risk import (
    REASON_CASH, REASON_EXPOSURE, REASON_MARKET, REASON_RESERVE, REASON_TRADE,
    buy_budget, clip_levels,
)
from bot.fees import taker_fee_usdc
from tests.copy_harness import SLUG, FakeSession, build_engine, cfg, trade

D = Decimal


def test_budget_picks_the_tightest_limit():
    common = dict(cash=D("4500"), equity=D("4500"), market_cost=D("0"), exposure=D("0"))
    assert buy_budget(**common).binding == REASON_CASH
    b = buy_budget(**common, reserve_pct=D("30"), trade_pct=D("5"))
    assert b.binding == REASON_TRADE and b.amount == D("225")
    b = buy_budget(**{**common, "market_cost": D("600")}, market_pct=D("15"), trade_pct=D("5"))
    assert b.binding == REASON_MARKET and b.amount == D("75")
    b = buy_budget(**{**common, "exposure": D("3100")}, exposure_pct=D("70"), trade_pct=D("5"))
    assert b.binding == REASON_EXPOSURE and b.amount == D("50")
    b = buy_budget(**{**common, "cash": D("1400")}, reserve_pct=D("30"))
    assert b.binding == REASON_RESERVE and b.amount == D("50")


def test_budget_never_goes_negative_and_ignores_disabled_limits():
    b = buy_budget(cash=D("-5"), equity=D("100"), market_cost=D("999"), exposure=D("999"),
                   market_pct=D("10"), exposure_pct=D("10"))
    assert b.amount == 0
    b = buy_budget(cash=D("10"), equity=D("100"), market_cost=D("0"), exposure=D("0"),
                   trade_pct=D("0"), trade_usd=D("0"))
    assert b.binding == REASON_CASH


def test_clip_levels_respects_budget_including_fees():
    levels = [(D("0.50"), D("10")), (D("0.55"), D("10"))]
    for budget in (D("0"), D("0.3"), D("1"), D("5"), D("7.5"), D("11"), D("100")):
        out = clip_levels(levels, budget, D("0.07"))
        spent = sum(px * sz + taker_fee_usdc(sz, px, D("0.07"), 1) for px, sz in out)
        assert spent <= budget
        assert all(sz > 0 for _, sz in out)
    assert clip_levels(levels, D("100"), D("0")) == levels


def _engine(**overrides):
    session = FakeSession()
    config = cfg(copy_size_mode="scale", copy_scale=1, **overrides)
    engine = build_engine(session, config)
    asyncio.run(engine._copy_wallet_tick())  # seed
    return session, engine


def test_trade_cap_reduces_a_large_copy_instead_of_dropping_it():
    session, engine = _engine(copy_max_trade_pct=5)  # 5% of $1000 = $50
    session.trades = [trade("0xbig", outcome="Up", side="BUY", price="0.60", size="500", ts=1_000_101)]
    asyncio.run(engine._copy_wallet_tick())
    row = engine.ledger.copies("paper")[-1]
    assert row["status"] == "PARTIAL" and row["reason"] == "capped by trade cap"
    lot = engine.portfolio.markets[SLUG].lot("Up")
    assert lot.cost + lot.fees <= D("50")
    assert engine.ledger.events("paper")[0]["status"] == "PARTIAL"
    assert engine.verify_accounting(full=True)["ok"]
    engine.ledger.close()


def test_market_cap_accumulates_across_events():
    session, engine = _engine(copy_max_trade_pct=0, copy_max_market_pct=10)  # $100 per market
    for i in range(5):
        session.trades.append(trade(f"0x{i}", outcome="Up", side="BUY", price="0.60", size="50", ts=1_000_101 + i))
        asyncio.run(engine._copy_wallet_tick())
    book = engine.portfolio.markets[SLUG]
    assert book.cost_basis() <= D("100")
    statuses = [r["status"] for r in engine.ledger.copies("paper")]
    assert statuses[:3] == ["FILLED", "FILLED", "FILLED"]
    assert statuses[3] == "PARTIAL" and statuses[4] == "SKIPPED"
    engine.ledger.close()


def test_insufficient_funds_reduce_then_skip_and_cash_never_goes_negative():
    session, engine = _engine(copy_max_trade_pct=0, copy_max_market_pct=0, copy_max_exposure_pct=0)
    engine.portfolio.cash = D("1")
    engine.portfolio.initial_cash = D("1")
    engine.ledger.conn.execute("DELETE FROM journal")
    engine.ledger.conn.commit()
    engine._ensure_journal_opening()
    session.trades = [trade("0xpoor", outcome="Up", side="BUY", price="0.60", size="100", ts=1_000_101)]
    asyncio.run(engine._copy_wallet_tick())
    row = engine.ledger.copies("paper")[-1]
    assert row["status"] == "PARTIAL" and row["reason"] == "capped by not enough cash"
    assert D(row["our_size"]) == D("1.66")
    assert engine.portfolio.cash >= 0
    # What is left ($0.004) cannot buy the 1-share minimum: a recorded skip.
    session.trades.append(trade("0xpoorer", outcome="Up", side="BUY", price="0.60", size="100", ts=1_000_102))
    asyncio.run(engine._copy_wallet_tick())
    row = engine.ledger.copies("paper")[-1]
    assert row["status"] == "SKIPPED" and row["reason"] == "not enough cash"
    assert engine.portfolio.cash >= 0
    assert engine.verify_accounting(full=True)["ok"]
    engine.ledger.close()


def test_exact_mode_never_reduces_size_it_skips():
    session = FakeSession()
    engine = build_engine(session, cfg(copy_size_mode="exact", copy_max_trade_pct=1))  # $10
    asyncio.run(engine._copy_wallet_tick())
    session.trades = [trade("0xexact", outcome="Up", side="BUY", price="0.60", size="100", ts=1_000_101)]
    asyncio.run(engine._copy_wallet_tick())
    row = engine.ledger.copies("paper")[-1]
    assert row["status"] == "SKIPPED" and row["reason"] == "trade cap"
    assert SLUG not in engine.portfolio.markets or engine.portfolio.markets[SLUG].open_shares() == 0
    engine.ledger.close()


def test_wide_spread_is_skipped():
    session = FakeSession()
    books = {"tok-Up": ([{"price": "0.30", "size": "100"}], [{"price": "0.60", "size": "100"}])}
    engine = build_engine(session, cfg(), books=books)
    asyncio.run(engine._copy_wallet_tick())
    session.trades = [trade("0xspread", outcome="Up", side="BUY", price="0.60", size="5", ts=1_000_101)]
    asyncio.run(engine._copy_wallet_tick())
    assert engine.ledger.copies("paper")[-1]["reason"] == "spread too wide"
    engine.ledger.close()


def test_stale_book_is_skipped():
    session = FakeSession()
    engine = build_engine(session, cfg())
    asyncio.run(engine._copy_wallet_tick())
    original = engine._book

    async def stale_book(token):
        bids, asks = await original(token)
        engine._book_meta[token] = {"timestamp": "900000", "received_at": 1_000_100.0}  # 100 100 s old
        return bids, asks

    engine._book = stale_book  # type: ignore[method-assign]
    session.trades = [trade("0xold-book", outcome="Up", side="BUY", price="0.60", size="5", ts=1_000_101)]
    asyncio.run(engine._copy_wallet_tick())
    assert engine.ledger.copies("paper")[-1]["reason"] == "stale book"
    engine.ledger.close()


def test_empty_book_waits_then_records_nothing_until_market_end():
    session = FakeSession()
    engine = build_engine(session, cfg(), books={})
    asyncio.run(engine._copy_wallet_tick())
    session.trades = [trade("0xempty", outcome="Up", side="BUY", price="0.60", size="5", ts=1_000_101)]
    asyncio.run(engine._copy_wallet_tick())
    # Inside the window an empty book is retried, not consumed.
    assert engine.ledger.copies("paper") == []
    assert engine.portfolio.cash == D("1000")
    engine.ledger.close()


def test_stale_event_is_skipped():
    session = FakeSession()
    engine = build_engine(session, cfg(copy_max_event_age_s=30))
    asyncio.run(engine._copy_wallet_tick())
    # Event 51 s old at a 30 s limit.
    session.trades = [trade("0xlate", outcome="Up", side="BUY", price="0.60", size="5", ts=1_000_000)]
    engine._copy_seed_after_ts = 0
    asyncio.run(engine._copy_wallet_tick())
    rows = engine.ledger.copies("paper")
    assert rows and rows[-1]["reason"] == "stale event"
    engine.ledger.close()


def test_book_min_order_size_overrides_metadata_default():
    session = FakeSession()
    engine = build_engine(session, cfg(), min_shares="1")
    original = engine._book

    async def book_with_meta(token):
        bids, asks = await original(token)
        engine._book_meta[token] = {"min_order_size": "5", "timestamp": None}
        return bids, asks

    engine._book = book_with_meta  # type: ignore[method-assign]
    asyncio.run(engine._copy_wallet_tick())
    session.trades = [trade("0xm", outcome="Up", side="BUY", price="0.60", size="6", ts=1_000_101)]
    asyncio.run(engine._copy_wallet_tick())
    assert engine.windows[SLUG].min_shares == D("5")
    engine.ledger.close()
