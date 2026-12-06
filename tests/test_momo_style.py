"""mo-money style (MAKER_STYLE=momo): bid only the model's favourite.

On the mo-money wallet (512 BTC 5m windows) buying the side the model gives
>= 65% at no more than fair + 3c earned +7.3%; on our own 03-05.12 fills the
same filter was +$195 while everything else lost $208."""

from __future__ import annotations

import asyncio
import time
from decimal import Decimal as D

from bot.config import BotConfig
from bot.engine import TradingEngine, Window, _strategy_lines
from bot.fair_value import FairQuote, SecondPrices


def _run(tmp_path, p_up: float, **over):
    over.setdefault("maker_style", "momo")
    cfg = BotConfig(db_path=str(tmp_path / f"m{p_up}{over}.db".replace(" ", "")), strategy="maker_ladder",
                    bankroll_usd=400, **over)
    engine = TradingEngine(cfg)
    engine._live_resize()
    engine.paused = False
    now = time.time()
    window = Window(slug="btc-updown-5m-1", asset="BTC", timeframe="5m", condition_id="c",
                    tokens={"Up": "tu", "Down": "td"}, start_ts=now - 60, end_ts=now + 240,
                    tick=D("0.01"), min_shares=D("5"), fee_rate=D("0"), fee_exponent=D("1"))
    engine.windows[window.slug] = window
    up_bid = round(p_up - 0.02, 2)
    dn_bid = round(1 - p_up - 0.02, 2)
    books = {"tu": ([{"price": str(up_bid), "size": "100"}], [{"price": str(round(up_bid + 0.02, 2)), "size": "100"}]),
             "td": ([{"price": str(dn_bid), "size": "100"}], [{"price": str(round(dn_bid + 0.02, 2)), "size": "100"}])}

    async def book(token):
        return books[token]

    async def nothing(*a, **k):
        return []

    engine._book = book  # type: ignore[method-assign]
    engine._paper_prints = nothing  # type: ignore[method-assign]
    prices = SecondPrices(keep_s=3600)
    sec = int(now)
    for s in range(sec - 120, sec + 1):
        prices.add(s + 0.5, 45000.0, now=s + 0.5)

    class Spot:
        def status(self):
            return {"price": 45000.0, "lag_ms": 100, "source": "test", "last_error": ""}

        def healthy(self, now=None):
            return True
    spot = Spot()
    spot.prices = prices  # type: ignore[attr-defined]
    engine.spot = spot
    engine._fair = lambda w, at=None: FairQuote(p_up=p_up, start_avg=45000.0, expected_end_avg=45000.0, sd=30.0,
                                               sigma_1s=5.0, spot=45000.0, move=0.0)  # type: ignore[assignment]
    asyncio.run(engine._on_window(window))
    return engine, window


def _orders(engine):
    return list(engine.paper.orders.values())


def test_bids_only_the_favourite_and_not_far_above_fair(tmp_path):
    engine, _ = _run(tmp_path, p_up=0.72)
    try:
        orders = _orders(engine)
        assert orders, "favourite must be quoted"
        assert {o.outcome for o in orders} == {"Up"}
        assert all(D(str(o.price)) <= D("0.75") for o in orders)
    finally:
        engine.ledger.close()
    engine, _ = _run(tmp_path, p_up=0.25)
    try:
        assert {o.outcome for o in _orders(engine)} == {"Down"}
    finally:
        engine.ledger.close()


def test_no_clear_favourite_no_bids_and_reason(tmp_path):
    engine, window = _run(tmp_path, p_up=0.58)
    try:
        assert _orders(engine) == []
        assert window.plan["why"].startswith("нет явного фаворита: модель 58% < 65%")
    finally:
        engine.ledger.close()


def test_classic_style_still_quotes_both_sides(tmp_path):
    engine, _ = _run(tmp_path, p_up=0.58, maker_style="classic")
    try:
        assert {o.outcome for o in _orders(engine)} == {"Up", "Down"}
    finally:
        engine.ledger.close()


def test_env_default_is_momo_and_can_be_switched(monkeypatch):
    monkeypatch.delenv("MAKER_STYLE", raising=False)
    assert BotConfig.from_env().maker_style == "momo"
    monkeypatch.setenv("MAKER_STYLE", "classic")
    assert BotConfig.from_env().maker_style == "classic"
    monkeypatch.setenv("MAKER_STYLE", "nonsense")
    assert BotConfig.from_env().maker_style == "momo"


def test_strategy_text_describes_momo(tmp_path):
    cfg = BotConfig(db_path=str(tmp_path / "x.db"), strategy="maker_ladder", maker_style="momo")
    text = " ".join(_strategy_lines(cfg))
    assert "mo-money" in text and "фаворит" in text


def test_pulse_and_app_show_the_style(tmp_path):
    engine, _ = _run(tmp_path, p_up=0.72)
    try:
        p = engine.pulse()
        assert p["style"] == "momo" and p["fav_min"] == 0.65 and p["fav_over"] == 0.03
    finally:
        engine.ledger.close()
    from pathlib import Path
    assert "styleTag" in (Path(__file__).parent.parent / "bot" / "static" / "app.html").read_text(encoding="utf-8")
