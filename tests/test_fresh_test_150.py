"""$150 paper test (03.12): new rules, % limits, one-time fresh start with backup."""

from __future__ import annotations

import asyncio
import os
import sqlite3
from decimal import Decimal as D

from bot.config import BotConfig
from bot.engine import TradingEngine
from bot.strategy import SideBook, plan_quotes


def _cfg(tmp_path, **kw):
    return BotConfig(db_path=str(tmp_path / "maker.db"), strategy="maker_ladder", **kw)


def test_new_rules_are_the_defaults():
    cfg = BotConfig(db_path="x.db", strategy="maker_ladder")
    assert cfg.maker_min_edge == 0.03 and cfg.maker_hedge_over == 0.0 and cfg.maker_auto_limits


def test_hedge_never_pays_over_the_model():
    sides = [SideBook("Up", D("0.60"), D("0.62"), D("50")), SideBook("Down", D("0.37"), D("0.39"), D("50"))]
    quotes = plan_quotes(sides, tick=D("0.01"), min_shares=D("5"), share_step=D("0.01"), clip_usd=D("10"),
                         window_spent=D("5"), window_cap=D("50"), side_spent={}, free_cash=D("500"),
                         total_exposure=D("5"), exposure_cap=D("500"), held_avg={"Up": D("0.55")},
                         held_shares={"Up": D("10")}, hedge_cap=D("1.0"), fair_up=D("0.62"),
                         min_edge=D("0.03"), hedge_over_fair=D("0"), fair_move=D("0"), rung_shares=D("5"))
    downs = [q for q in quotes if q.outcome == "Down"]
    assert downs and all(q.price <= D("0.38") for q in downs)


def test_150_dollars_trade_like_a_real_account_of_that_size(tmp_path):
    engine = TradingEngine(_cfg(tmp_path, bankroll_usd=150))
    try:
        engine._live_resize()
        cfg = engine.cfg
        assert cfg.max_window_risk_usd == 10          # floor: the exchange minimum must fit
        assert cfg.max_total_exposure_usd == 38.4     # 25.6 %
        assert cfg.order_clip_usd == 3 and cfg.rung_shares == 5
        assert cfg.max_daily_loss_usd == 30           # 20 %
        engine.adjust_capital("850")                  # grows with the account
        assert engine.cfg.max_window_risk_usd == 32 and engine.cfg.max_total_exposure_usd == 256
    finally:
        engine.ledger.close()


def test_fresh_start_backs_up_then_starts_at_the_new_bankroll_once(tmp_path):
    old = TradingEngine(_cfg(tmp_path, bankroll_usd=2500))
    old.portfolio.buy_fill(slug="btc-updown-5m-1", condition_id="c", asset="BTC", timeframe="5m",
                           outcome="Up", shares=D("10"), price=D("0.4"), fee=D("0"))
    old.ledger.record_fill(mode="paper", slug="btc-updown-5m-1", condition_id="c", asset="BTC", timeframe="5m",
                           outcome="Up", role="MAKER", shares=D("10"), price=D("0.4"), notional=D("4"),
                           fee=D("0"), order_id="o1")
    old._persist()
    old.ledger.close()

    fresh = TradingEngine(_cfg(tmp_path, bankroll_usd=150, maker_reset_id="t150"))
    try:
        assert fresh.portfolio.initial_cash == D("150") and fresh.portfolio.cash == D("150")
        assert not fresh.portfolio.markets
        assert fresh.ledger.stats("paper")["fills"] == 0
        # Production 03.12: a note written before the event feed existed was
        # reported as a failed reset and paused the account.
        assert fresh._reset_error == "" and not fresh.manual_pause
        assert "Новый тест" in fresh._fresh_note
    finally:
        fresh.ledger.close()
    backups = [f for f in os.listdir(tmp_path) if ".pre-reset-" in f]
    assert len(backups) == 1
    conn = sqlite3.connect(tmp_path / backups[0])
    assert conn.execute("SELECT COUNT(*) FROM fills").fetchone()[0] == 1, "old history kept in the backup"
    conn.close()

    again = TradingEngine(_cfg(tmp_path, bankroll_usd=150, maker_reset_id="t150"))
    try:
        again.portfolio.buy_fill(slug="btc-updown-5m-2", condition_id="c", asset="BTC", timeframe="5m",
                                 outcome="Up", shares=D("5"), price=D("0.4"), fee=D("0"))
        again._persist()
    finally:
        again.ledger.close()
    third = TradingEngine(_cfg(tmp_path, bankroll_usd=150, maker_reset_id="t150"))
    try:
        assert "btc-updown-5m-2" in third.portfolio.markets, "a redeploy never resets twice"
    finally:
        third.ledger.close()
    assert len([f for f in os.listdir(tmp_path) if ".pre-reset-" in f]) == 1


def test_cautious_twin_resets_too_but_the_real_account_never(tmp_path):
    cfg = _cfg(tmp_path, bankroll_usd=150, maker_reset_id="t150", maker_twin=True)
    assert cfg.cautious_config().maker_reset_id == "t150"
    assert cfg.live_config().maker_reset_id == ""


def test_paper_settings_screen_shows_percent_limits(tmp_path):
    from bot.telegram_ctl import TelegramController

    engine = TradingEngine(_cfg(tmp_path, bankroll_usd=150))
    try:
        engine._live_resize()
        text, kb = asyncio.run(TelegramController(engine).handle("set", callback=True))
        assert "3.2% → до $10" in text and "3¢" in text
        data = [b["callback_data"] for r in kb["inline_keyboard"] for b in r]
        assert "si:live_window_pct" in data
    finally:
        engine.ledger.close()


def test_window_closed_message_is_plain(tmp_path):
    engine = TradingEngine(_cfg(tmp_path, bankroll_usd=150))
    try:
        engine.portfolio.realized = D("15.31")
        engine.portfolio.cash = D("165.31")
        win = engine._window_closed_text("Up", D("7.469643"))
        assert win == "✅ Рынок закрыт · победил «Вверх» · +$7.47 · на счёте $165.31"
        loss = engine._window_closed_text("Down", D("-4.481707"))
        assert loss.startswith("🔻 Рынок закрыт · победил «Вниз» · −$4.48")
        assert engine._window_closed_text("Up", D("0")).startswith("➖ Рынок закрыт")
        engine.portfolio.realized = D("-3")
        engine.portfolio.cash = D("147")
        assert engine._window_closed_text("Up", D("1")).endswith("на счёте $147.00")
        assert "\n" not in win, "one short line, as before"
        # Open bets elsewhere: the same (approximate) total as the main screen.
        engine.portfolio.buy_fill(slug="btc-updown-5m-9", condition_id="c", asset="BTC", timeframe="5m",
                                  outcome="Up", shares=D("10"), price=D("0.40"), fee=D("0"))
        engine._set_mark("btc-updown-5m-9", "Up", D("0.50"))
        assert engine._window_closed_text("Up", D("1")).endswith("на счёте ≈$148.00")
    finally:
        engine.ledger.close()


def test_small_budget_still_closes_the_pair():
    """Production 03.12 ($150, $10 per market): after $9 on the first side the
    $1 left could never pay for the other side, so the bot held one side only."""
    sides = [SideBook("Up", D("0.53"), D("0.54"), D("50")), SideBook("Down", D("0.44"), D("0.45"), D("50"))]
    common = dict(tick=D("0.01"), min_shares=D("5"), share_step=D("0.01"), clip_usd=D("3"),
                  window_cap=D("10"), free_cash=D("140"), exposure_cap=D("38"),
                  held_avg={"Up": D("0.52")}, held_shares={"Up": D("15")}, hedge_cap=D("1.0"),
                  fair_up=D("0.52"), min_edge=D("0.03"), hedge_over_fair=D("0"), fair_move=D("0"),
                  rung_shares=D("5"))
    quotes = plan_quotes(sides, window_spent=D("9.00"), side_spent={"Up": D("9.00")},
                         total_exposure=D("9.00"), **common)
    downs = [q for q in quotes if q.outcome == "Down"]
    assert downs, "the pair must still be closable"
    assert not [q for q in quotes if q.outcome == "Up"], "no more of the first side over the budget"
    assert all(q.price <= D("0.48") for q in downs), "hedge never above the model (48¢)"
    assert sum(q.shares for q in downs) <= D("15")
    # The account cap still binds the hedge.
    assert plan_quotes(sides, window_spent=D("7.80"), side_spent={"Up": D("7.80")},
                       total_exposure=D("38"), **common) == []


def _plan(held, avg, sides, fair, spent, free=D("100"), total=D("20")):
    return plan_quotes(sides, tick=D("0.01"), min_shares=D("5"), share_step=D("0.01"), clip_usd=D("3"),
                       window_spent=spent, window_cap=D("10"), side_spent={o: held[o] * avg[o] for o in held},
                       free_cash=free, total_exposure=total, exposure_cap=D("38.4"), held_avg=avg,
                       held_shares=held, hedge_cap=D("1.0"), fair_up=fair, min_edge=D("0.03"),
                       hedge_over_fair=D("0"), fair_move=D("0"), rung_shares=D("5"))


def test_pair_check_uses_what_is_really_bought():
    """Audit 03.12: holding 5 Up @ 89c, the plan bid Up @ 32c and Down @ 30c
    together and judged the pair by the Up average *if* the 32c bid filled.
    If only Down fills, the pair costs 89 + 30 = $1.19."""
    sides = [SideBook("Up", D("0.37"), D("0.38"), D("1")), SideBook("Down", D("0.30"), D("0.31"), D("1"))]
    quotes = _plan({"Up": D("5")}, {"Up": D("0.89")}, sides, D("0.3574"), D("7.45"))
    assert not [q for q in quotes if q.outcome == "Down" and q.price + D("0.89") > 1]


def test_only_the_missing_shares_skip_the_market_budget():
    """Production 17:30: 0.26 share was missing for a pair; a 5-share order
    (the exchange minimum) went out of budget, 4.74 shares of it one-sided."""
    sides = [SideBook("Up", D("0.33"), D("0.34"), D("50")), SideBook("Down", D("0.62"), D("0.63"), D("50"))]
    held, avg = {"Up": D("5"), "Down": D("5.263158")}, {"Up": D("0.34"), "Down": D("0.64")}
    quotes = _plan(held, avg, sides, D("0.40"), D("10.10"))
    assert quotes == [], "budget used up: 4.74 one-sided shares do not fit"
    # With budget left the same order is fine.
    assert [q for q in _plan(held, avg, sides, D("0.40"), D("5.00")) if q.outcome == "Up"]
