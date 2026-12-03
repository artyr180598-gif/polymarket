"""Full maker market lifecycle, checked by the independent raw-table audit."""

from __future__ import annotations

import asyncio
import sqlite3
import sys
from decimal import Decimal
from pathlib import Path

from bot.config import BotConfig
from bot.engine import TradingEngine, Window
from bot.execution import Fill
from bot.telegram_ctl import TelegramController

from bot.audit import audit  # noqa: E402

SLUG = "btc-updown-5m-1796074800"


def _window() -> Window:
    return Window(slug=SLUG, asset="BTC", timeframe="5m", condition_id="cond",
                  tokens={"Up": "tok-up", "Down": "tok-down"}, start_ts=1, end_ts=2,
                  tick=Decimal("0.01"), min_shares=Decimal("5"), fee_rate=Decimal("0"),
                  fee_exponent=Decimal("1"))


def _lifecycle(tmp_path, winner: str):
    db = str(tmp_path / "polybot-maker.db")
    engine = TradingEngine(BotConfig(db_path=db, strategy="maker_ladder", bankroll_usd=2500))
    window = _window()
    engine.windows[SLUG] = window
    # Resting bids are locked, then filled by the paper broker.
    up = engine.paper.place(outcome="Up", token_id="tok-up", price=Decimal("0.64"), shares=Decimal("10"),
                            best_ask=Decimal("0.65"), bid_size_at_price=Decimal("0"))
    down = engine.paper.place(outcome="Down", token_id="tok-down", price=Decimal("0.30"), shares=Decimal("6"),
                              best_ask=Decimal("0.31"), bid_size_at_price=Decimal("0"))
    engine._apply_fill(window, Fill(order_id=up, outcome="Up", shares=Decimal("10"), price=Decimal("0.64"),
                                    fee=Decimal("0"), role="MAKER"))
    engine._apply_fill(window, Fill(order_id=down, outcome="Down", shares=Decimal("6"), price=Decimal("0.30"),
                                    fee=Decimal("0"), role="MAKER"))
    merged = asyncio.run(engine._merge(window))   # 6 pairs at 0.94 → +0.36
    assert merged == Decimal("0.36")

    async def official(_w):
        return winner

    engine._official_winner = official  # type: ignore[method-assign]
    engine._session = object()
    asyncio.run(engine._resolve(window))
    return engine, db


def test_winning_leftover_is_paid_and_every_number_reconciles(tmp_path):
    engine, db = _lifecycle(tmp_path, "Up")
    try:
        # Spent 6.40 + 1.80 = 8.20; merge returns 6; 4 leftover Up shares pay $4.
        assert engine.portfolio.cash == Decimal("2501.80")
        assert engine.portfolio.realized == Decimal("1.80")
        assert engine.portfolio.reserved == 0 and engine.portfolio.locks == {}
        row = engine.ledger.recent_resolutions("paper")[0]
        assert row["winner"] == "Up" and Decimal(row["payout"]) == 4 and Decimal(row["pnl"]) == Decimal("1.8")
        assert engine.verify_accounting(full=True)["ok"]
        report = audit(db)
        assert report["ok"], report["problems"]
        assert report["closed_markets"] == 1
    finally:
        engine.ledger.close()


def test_losing_leftover_is_a_loss_not_a_disappearance(tmp_path):
    engine, db = _lifecycle(tmp_path, "Down")
    try:
        # Leftover 4 Up shares (cost 2.56) pay 0; merge +0.36 → market −2.20.
        assert engine.portfolio.realized == Decimal("-2.20")
        assert engine.portfolio.cash == Decimal("2497.80")
        assert engine.portfolio.cash == engine.portfolio.initial_cash + engine.portfolio.realized
        assert audit(db)["ok"]
    finally:
        engine.ledger.close()


def test_audit_detects_a_tampered_fill(tmp_path):
    engine, db = _lifecycle(tmp_path, "Up")
    engine.ledger.close()
    conn = sqlite3.connect(db)
    conn.execute("UPDATE fills SET price = '0.50', notional = '5.0' WHERE outcome = 'Up'")
    conn.commit()
    conn.close()
    report = audit(db)
    assert not report["ok"]
    assert any("cash" in p or "result" in p for p in report["problems"])


def test_maker_portfolio_screen_explains_where_the_money_is(tmp_path):
    engine, _ = _lifecycle(tmp_path, "Up")
    try:
        text, _ = asyncio.run(TelegramController(engine).handle("pf", callback=True))
        assert "Итоги" in text and "в заявках" in text and "Можно вложить ещё" in text
        assert "Резерв безопасности" not in text
        assert "+$1.80" in text
    finally:
        engine.ledger.close()


def test_official_result_is_polled_at_most_every_ten_seconds(tmp_path):
    engine = TradingEngine(BotConfig(db_path=str(tmp_path / "m.db"), strategy="maker_ladder", bankroll_usd=2500))
    try:
        window = _window()  # ended long ago
        calls = []

        async def resolve(w):
            calls.append(w.slug)

        async def merge(_w):
            return Decimal(0)

        engine._resolve = resolve  # type: ignore[method-assign]
        engine._merge = merge  # type: ignore[method-assign]
        for _ in range(5):
            asyncio.run(engine._on_window(window))
        assert calls == [SLUG]
        window.resolve_at -= 11
        asyncio.run(engine._on_window(window))
        assert calls == [SLUG, SLUG]
    finally:
        engine.ledger.close()


def test_fully_paired_market_still_reports_its_result(tmp_path):
    """Audit 03.12: a market where every pair was exchanged for $1 closed silently."""
    engine = TradingEngine(BotConfig(db_path=str(tmp_path / "m.db"), strategy="maker_ladder", bankroll_usd=150))
    sent = []
    engine.set_notifier(sent.append)
    window = _window()
    engine.windows[SLUG] = window
    try:
        for outcome, price in (("Up", "0.60"), ("Down", "0.33")):
            oid = engine.paper.place(outcome=outcome, token_id=f"tok-{outcome.lower()}", price=Decimal(price),
                                     shares=Decimal("10"), best_ask=Decimal("0.99"), bid_size_at_price=Decimal("0"))
            engine._apply_fill(window, Fill(order_id=oid, outcome=outcome, shares=Decimal("10"),
                                            price=Decimal(price), fee=Decimal("0"), role="MAKER"))
        assert asyncio.run(engine._merge(window)) == Decimal("0.70")

        async def official(_w):
            return "Down"

        engine._official_winner = official  # type: ignore[method-assign]
        engine._session = object()
        asyncio.run(engine._resolve(window))
        assert window.resolved
        assert sent == ["✅ Рынок закрыт · победил «Вниз» · +$0.70 · на счёте $150.70"]
        assert engine.verify_accounting(full=True)["ok"]
    finally:
        engine.ledger.close()
