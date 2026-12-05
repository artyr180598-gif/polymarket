"""No bid on the side BTC is moving against (MAKER_TREND_S / MAKER_TREND_Z).

Production 03-05.12 (4525 fills): bids on the side BTC had moved against by
more than one sigma over the last 60 s lost $116 on $702, negative in all
three days. The other side keeps quoting."""

from __future__ import annotations

import asyncio
import time
from decimal import Decimal as D

from bot.config import BotConfig
from bot.engine import TradingEngine, Window, _strategy_lines
from bot.fair_value import FairQuote, SecondPrices
from bot.strategy import SideBook, plan_quotes


def _run(tmp_path, move: float, **over):
    cfg = BotConfig(db_path=str(tmp_path / f"t{move}.db"), strategy="maker_ladder", bankroll_usd=400, **over)
    engine = TradingEngine(cfg)
    engine._live_resize()
    engine.paused = False
    now = time.time()
    window = Window(slug="btc-updown-5m-1", asset="BTC", timeframe="5m", condition_id="c",
                    tokens={"Up": "tu", "Down": "td"}, start_ts=now - 60, end_ts=now + 240,
                    tick=D("0.01"), min_shares=D("5"), fee_rate=D("0"), fee_exponent=D("1"))
    engine.windows[window.slug] = window
    books = {"tu": ([{"price": "0.45", "size": "100"}], [{"price": "0.47", "size": "100"}]),
             "td": ([{"price": "0.45", "size": "100"}], [{"price": "0.47", "size": "100"}])}

    async def book(token):
        return books[token]

    async def nothing(*a, **k):
        return []

    engine._book = book  # type: ignore[method-assign]
    engine._paper_prints = nothing  # type: ignore[method-assign]
    prices = SecondPrices(keep_s=3600)
    sec = int(now)
    for s in range(sec - 120, sec + 1):   # flat, then `move` dollars in the last 60 s
        frac = 0.0 if s <= sec - 60 else (s - (sec - 60)) / 60
        prices.add(s + 0.5, 45000.0 + move * frac, now=s + 0.5)

    class Spot:
        def status(self):
            return {"price": 45000.0 + move, "lag_ms": 100, "source": "test", "last_error": ""}

        def healthy(self, now=None):
            return True
    spot = Spot()
    spot.prices = prices  # type: ignore[attr-defined]
    engine.spot = spot
    # sigma 5 $/s: one sigma over 60 s is about $39.
    engine._fair = lambda w, at=None: FairQuote(p_up=0.55, start_avg=45000.0, expected_end_avg=45000.0, sd=30.0,
                                               sigma_1s=5.0, spot=45000.0, move=0.0)  # type: ignore[assignment]
    asyncio.run(engine._on_window(window))
    return engine, window


def _sides(engine):
    return {o.outcome for o in engine.paper.orders.values()}


def test_falling_btc_blocks_up_keeps_down(tmp_path):
    engine, window = _run(tmp_path, move=-60.0)
    try:
        assert _sides(engine) == {"Down"}
    finally:
        engine.ledger.close()


def test_rising_btc_blocks_down_keeps_up(tmp_path):
    engine, window = _run(tmp_path, move=60.0)
    try:
        assert _sides(engine) == {"Up"}
    finally:
        engine.ledger.close()


def test_small_move_and_switch_off_quote_both(tmp_path):
    engine, _ = _run(tmp_path, move=-20.0)        # half a sigma
    try:
        assert _sides(engine) == {"Up", "Down"}
    finally:
        engine.ledger.close()
    engine, _ = _run(tmp_path / "off", move=-60.0, maker_trend_z=0.0)
    try:
        assert _sides(engine) == {"Up", "Down"}
    finally:
        engine.ledger.close()


def test_blocked_side_gets_no_pair_closing_bid_either():
    sides = [SideBook("Up", D("0.45"), D("0.47")), SideBook("Down", D("0.45"), D("0.47"))]
    base = dict(tick=D("0.01"), min_shares=D("5"), share_step=D("0.01"), clip_usd=D("16"),
                window_spent=D("4.5"), window_cap=D("80"), side_spent={}, free_cash=D("2500"),
                total_exposure=D("4.5"), exposure_cap=D("640"), hedge_cap=D("1.00"),
                held_shares={"Down": D("10")}, held_avg={"Down": D("0.45")}, fair_up=D("0.55"))
    assert any(q.outcome == "Up" for q in plan_quotes(sides, **base))
    assert not any(q.outcome == "Up" for q in plan_quotes(sides, blocked_sides={"Up"}, **base))


def test_rule_is_explained_and_vol_pause_is_off_by_default(tmp_path):
    cfg = BotConfig(db_path=str(tmp_path / "x.db"), strategy="maker_ladder")
    assert cfg.cautious_config().maker_trend_z == 1.0
    assert cfg.maker_max_vol_bps == 0.0
    text = " ".join(_strategy_lines(cfg))
    assert "против движения" in text and "мечется" not in text
