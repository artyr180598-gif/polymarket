"""Last seconds of a window: no bids on a side the model calls unlikely.

Production 03-04.12: bids on a side under 30% placed in the last 2 minutes
lost 42% of their cost (−$54), negative in all three periods checked."""

from __future__ import annotations

import time
from decimal import Decimal as D

from bot.config import BotConfig
from bot.engine import TradingEngine, Window, _strategy_lines
from bot.strategy import SideBook, plan_quotes

SIDES = [SideBook("Up", D("0.74"), D("0.76"), D("50")), SideBook("Down", D("0.20"), D("0.22"), D("50"))]
COMMON = dict(tick=D("0.01"), min_shares=D("5"), share_step=D("0.01"), clip_usd=D("3"), window_cap=D("20"),
              free_cash=D("500"), total_exposure=D("5"), exposure_cap=D("150"), hedge_cap=D("1.0"),
              fair_up=D("0.78"), min_edge=D("0.03"), hedge_over_fair=D("0"), fair_move=D("0"), rung_shares=D("5"))


def _sides(quotes):
    return {q.outcome for q in quotes}


def test_cheap_side_is_skipped_only_when_asked():
    held = dict(window_spent=D("7.4"), side_spent={"Up": D("7.4")}, held_avg={"Up": D("0.74")},
                held_shares={"Up": D("10")})
    assert "Down" in _sides(plan_quotes(SIDES, **held, **COMMON)), "a pair-closing bid exists normally"
    late = plan_quotes(SIDES, **held, min_side_fair=D("0.30"), **COMMON)
    assert "Down" not in _sides(late), "late: no bid on a 22% side, not even to close the pair"
    assert "Up" in _sides(late), "the favourite is still bought"


def test_engine_turns_it_on_in_the_last_two_minutes(tmp_path):
    cfg = BotConfig(db_path=str(tmp_path / "m.db"), strategy="maker_ladder", bankroll_usd=400)
    assert cfg.maker_late_cheap_s == 120 and cfg.maker_late_cheap_p == 0.30
    assert cfg.cautious_config().maker_late_cheap_p == 0.30, "the cautious account uses the same rule"
    text = "\n".join(_strategy_lines(cfg))
    assert "последние 120 с" in text and "ниже 30%" in text
    engine = TradingEngine(cfg)
    try:
        now = time.time()
        def window(left):
            return Window(slug="btc-updown-5m-1", asset="BTC", timeframe="5m", condition_id="c",
                          tokens={"Up": "tu", "Down": "td"}, start_ts=now + left - 300, end_ts=now + left,
                          tick=D("0.01"), min_shares=D("5"), fee_rate=D("0"), fee_exponent=D("1"))
        assert engine._late_cheap_floor(window(200)) == 0
        assert engine._late_cheap_floor(window(119)) == D("0.3")
        engine.cfg.maker_late_cheap_s = 0
        assert engine._late_cheap_floor(window(30)) == 0, "0 seconds switches the rule off"
    finally:
        engine.ledger.close()
