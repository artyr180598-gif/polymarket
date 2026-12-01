"""Quiet mid-window phase, daily stop off by default, latched daily stop,
and no result polling for markets the bot never traded."""

from __future__ import annotations

import asyncio
from decimal import Decimal

from bot.config import BotConfig
from bot.strategy import SideBook, plan_quotes

D = Decimal


def _plan(**kw):
    base = dict(
        tick=D("0.01"), min_shares=D("5"), share_step=D("0.01"), clip_usd=D("16"),
        window_spent=D("0"), window_cap=D("80"), side_spent={}, free_cash=D("2500"),
        total_exposure=D("0"), exposure_cap=D("640"), hedge_cap=D("1.00"),
    )
    base.update(kw)
    sides = [SideBook("Up", D("0.70"), D("0.71")), SideBook("Down", D("0.28"), D("0.30"))]
    return plan_quotes(sides, **base)


def test_quiet_phase_blocks_new_ladders_but_keeps_hedges():
    assert any(q.outcome == "Up" for q in _plan())
    assert _plan(allow_open=False) == []
    hedged = _plan(allow_open=False, held_shares={"Up": D("20")}, held_avg={"Up": D("0.70")})
    assert hedged and all(q.outcome == "Down" for q in hedged)


def test_daily_stop_and_loss_streak_are_off_by_default(monkeypatch):
    monkeypatch.delenv("MAX_DAILY_LOSS_USD", raising=False)
    monkeypatch.delenv("MAX_CONSECUTIVE_LOSSES", raising=False)
    cfg = BotConfig.from_env()
    assert cfg.max_daily_loss_usd == 0 and cfg.max_consecutive_losses == 0
    monkeypatch.setenv("MAX_DAILY_LOSS_USD", "0")
    assert BotConfig.from_env().max_daily_loss_usd == 0
    assert BotConfig.from_env().maker_timeframes == ["5m"]


def _engine(tmp_path, **over):
    from bot.engine import TradingEngine
    from tests.copy_harness import cfg

    return TradingEngine(cfg(db_path=str(tmp_path / "m.db"), strategy="maker_ladder", **over))


def test_no_halt_when_daily_stop_is_off(tmp_path):
    engine = _engine(tmp_path, max_daily_loss_usd=0.0)
    engine.portfolio.day_baseline = engine.portfolio.initial_cash + D("10000")  # huge "loss"
    engine._refresh_halt()
    assert engine.halt_reason == ""
    engine.ledger.close()


def test_daily_stop_latches_until_the_day_rolls(tmp_path):
    engine = _engine(tmp_path, max_daily_loss_usd=100.0)
    port = engine.portfolio
    port.day_baseline = port.initial_cash + D("150")
    engine._refresh_halt()
    assert engine.halt_reason.startswith("дневной лимит")
    notes = len(engine.events)
    port.day_baseline = port.initial_cash + D("50")  # marks recovered above the line
    for _ in range(5):
        engine._refresh_halt()
    assert engine.halt_reason.startswith("дневной лимит"), "must not flap back on"
    assert len(engine.events) == notes, "one stop message, not one per flap"
    port.day_key = "1999-01-01"  # next UTC day
    engine._halt_day = "1999-01-01"
    engine._refresh_halt()  # roll_day resets the baseline and the day
    assert engine.halt_reason == ""
    engine.ledger.close()


def test_untraded_ended_window_is_closed_without_polling(tmp_path):
    from bot.engine import Window

    engine = _engine(tmp_path)
    calls = []

    async def no_net(*a, **k):
        calls.append(a)
        return None

    engine._official_winner = no_net  # type: ignore[method-assign]
    engine._get_json = no_net  # type: ignore[method-assign]
    engine._session = object()
    window = Window(slug="btc-updown-5m-1", asset="BTC", timeframe="5m", condition_id="c",
                    tokens={"Up": "1", "Down": "2"}, start_ts=1, end_ts=2, tick=D("0.01"),
                    min_shares=D("5"), fee_rate=D("0"), fee_exponent=D("1"))
    engine.windows[window.slug] = window
    asyncio.run(engine._on_window(window))
    assert window.resolved and not calls
    engine.ledger.close()
