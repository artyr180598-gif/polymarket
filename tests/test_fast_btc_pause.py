"""No bids while BTC moves fast (10-minute volatility above MAKER_MAX_VOL_BPS).

Production 03-05.12 (4100 fills): above 3 bp/s the fills lost $232 (negative
in 3 of 4 periods); below they made $242."""

from __future__ import annotations

import asyncio
import time
from decimal import Decimal as D

from bot.config import BotConfig
from bot.engine import TradingEngine, Window, _strategy_lines
from bot.fair_value import FairQuote


def _run(tmp_path, sigma: float):
    cfg = BotConfig(db_path=str(tmp_path / f"m{sigma}.db"), strategy="maker_ladder", bankroll_usd=400,
                    maker_max_vol_bps=3.0)
    engine = TradingEngine(cfg)
    engine._live_resize()
    engine.paused = False
    now = time.time()
    window = Window(slug="btc-updown-5m-1", asset="BTC", timeframe="5m", condition_id="c",
                    tokens={"Up": "tu", "Down": "td"}, start_ts=now - 60, end_ts=now + 240,
                    tick=D("0.01"), min_shares=D("5"), fee_rate=D("0"), fee_exponent=D("1"))
    engine.windows[window.slug] = window
    books = {"tu": ([{"price": "0.55", "size": "100"}], [{"price": "0.57", "size": "100"}]),
             "td": ([{"price": "0.42", "size": "100"}], [{"price": "0.44", "size": "100"}])}

    async def book(token):
        return books[token]

    async def nothing(*a, **k):
        return []
    engine._book = book  # type: ignore[method-assign]
    engine._paper_prints = nothing  # type: ignore[method-assign]
    class Spot:
        def status(self):
            return {"price": 45000.0, "lag_ms": 100, "source": "test", "last_error": ""}

        def healthy(self, now=None):
            return True
    engine.spot = Spot()
    engine._fair = lambda w, at=None: FairQuote(p_up=0.62, start_avg=45000.0, expected_end_avg=45020.0, sd=30.0,
                                               sigma_1s=sigma, spot=45000.0, move=0.0)  # type: ignore[assignment]
    asyncio.run(engine._on_window(window))
    return engine, window


def test_fast_btc_places_nothing_and_says_why(tmp_path):
    engine, window = _run(tmp_path, sigma=20.0)          # 4.4 bp/s
    try:
        assert not engine.paper.orders
        assert "быстро" in window.plan["why"]
        engine.running = True
        quoting = [c for c in engine.health()["components"] if c["name"] == "quoting"]
        assert quoting and quoting[0]["status"] == "waiting" and "защита" in quoting[0]["text"]
    finally:
        engine.ledger.close()


def test_calm_btc_quotes_as_before(tmp_path):
    engine, window = _run(tmp_path, sigma=9.0)           # 2.0 bp/s
    try:
        assert engine.paper.orders, window.plan
    finally:
        engine.ledger.close()


def test_setting_defaults_and_text(tmp_path):
    cfg = BotConfig(db_path=str(tmp_path / "x.db"), strategy="maker_ladder", maker_max_vol_bps=3.0)
    assert cfg.cautious_config().maker_max_vol_bps == 3.0
    assert "мечется сильнее 3 б.п." in "\n".join(_strategy_lines(cfg))
    assert TradingEngine._vol_bps(None) is None
