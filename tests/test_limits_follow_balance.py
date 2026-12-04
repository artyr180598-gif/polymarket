"""Limits follow the account's current money, for paper and real alike."""

from __future__ import annotations

from decimal import Decimal as D

from tests.test_live_broker import _engine, _stop


def _grow(engine, amount: str) -> None:
    """Book a settled profit (or loss) the way a market result does."""
    engine.portfolio.cash += D(amount)
    engine.portfolio.realized += D(amount)


def test_real_account_limits_grow_with_profit_while_trading(tmp_path):
    engine, _ = _engine(tmp_path, balance="500")
    try:
        cfg = engine.cfg
        assert cfg.bankroll_usd == 500 and cfg.max_window_risk_usd == 16 and cfg.max_total_exposure_usd == 128
        _grow(engine, "250")
        engine._last_equity_ts = 0
        engine._housekeep_once()
        assert cfg.bankroll_usd == 750
        assert cfg.max_window_risk_usd == 24           # 3.2 %
        assert cfg.max_total_exposure_usd == 192       # 25.6 %
        assert cfg.max_daily_loss_usd == 150           # 20 %
        _grow(engine, "-150")                         # a loss shrinks them again
        engine._last_equity_ts = 0
        engine._housekeep_once()
        assert cfg.bankroll_usd == 600 and cfg.max_window_risk_usd == 19.2
    finally:
        _stop(engine)


def test_real_money_ceiling_still_holds(tmp_path):
    engine, _ = _engine(tmp_path, balance="500")
    try:
        engine.cfg.live_capital_usd = 600
        _grow(engine, "400")
        engine._live_resize()
        assert engine.cfg.bankroll_usd == 600 and engine.cfg.max_window_risk_usd == 19.2
    finally:
        _stop(engine)
