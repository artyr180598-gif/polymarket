"""Health status, statistics, operator settings and latency stages."""

from __future__ import annotations

import asyncio
import time
from decimal import Decimal

import pytest

from bot.engine import validate_setting
from tests.copy_harness import SLUG, FakeSession, activity, build_engine, cfg, trade

D = Decimal


def _seeded(config=None, **kw):
    session = FakeSession()
    engine = build_engine(session, config or cfg(**kw))
    asyncio.run(engine._copy_wallet_tick())
    return session, engine


def test_status_is_never_ok_without_fresh_data():
    session, engine = _seeded()
    engine.running = True
    # The feed answered but no wallet event yet: waiting, not "working".
    assert engine.health()["status"] == "waiting"
    session.trades = [trade("0x1", outcome="Up", side="BUY", price="0.60", size="5", ts=1_000_101)]
    asyncio.run(engine._copy_wallet_tick())
    engine.verify_accounting()
    assert engine.health()["status"] == "ok"
    # Feed silent longer than COPY_FEED_STALE_S: error.
    engine._copy_feed_last_ok["trades"] = time.monotonic() - 10_000
    assert engine.health()["status"] == "error"
    engine.paused = True
    assert engine.health()["status"] == "paused"
    engine.ledger.close()


def test_accounting_mismatch_turns_status_red():
    session, engine = _seeded()
    engine.running = True
    engine._copy_last_seen_at = engine._clock()
    engine.portfolio.cash += D("1")
    engine.verify_accounting()
    health = engine.health()
    assert health["status"] == "error"
    assert any(c["name"] == "accounting" and c["status"] == "error" for c in health["components"])
    engine.ledger.close()


def test_statistics_come_from_one_consistent_source():
    session, engine = _seeded()
    session.trades = [
        trade("0xb", outcome="Up", side="BUY", price="0.60", size="10", ts=1_000_101),
        trade("0xs", outcome="Up", side="SELL", price="0.60", size="4", ts=1_000_102),
    ]
    engine._test_books["tok-Up"] = ([{"price": "0.70", "size": "100"}], [{"price": "0.60", "size": "100"}])
    asyncio.run(engine._copy_wallet_tick())
    stats = engine.statistics()
    assert stats["accounting_ok"]
    assert D(stats["realized"]) == engine.portfolio.realized == D("0.4")
    assert D(stats["realized_today"]) == D("0.4") or stats["journal_since"]
    assert D(stats["total_pnl"]) == D(stats["equity"]) - D(stats["initial"])
    assert D(stats["cash"]) + D(stats["reserved"]) + D(stats["positions_value"]) == D(stats["equity"])
    assert stats["fates"] == {"EXECUTED": 2}
    assert stats["by_outcome"] == {"Up": "0.400000"}
    engine.ledger.close()


def test_flat_closed_market_appears_in_statistics():
    session, engine = _seeded()
    session.trades = [
        trade("0xb", outcome="Up", side="BUY", price="0.60", size="10", ts=1_000_101),
        trade("0xs", outcome="Up", side="SELL", price="0.60", size="10", ts=1_000_102),
    ]
    engine._test_books["tok-Up"] = ([{"price": "0.65", "size": "100"}], [{"price": "0.60", "size": "100"}])
    asyncio.run(engine._copy_wallet_tick())
    engine._clock = lambda: 1_000_400.0  # after the window ended
    asyncio.run(engine._copy_window_maintenance(engine.windows[SLUG]))
    rows = engine.ledger.recent_resolutions("paper")
    assert rows and rows[0]["winner"] == "FLAT" and D(rows[0]["pnl"]) == D("0.5")
    assert engine.statistics()["markets"] == 1
    engine.ledger.close()


def test_settings_are_validated_persisted_and_restored():
    with pytest.raises(ValueError):
        validate_setting("copy_max_trade_pct", "150")
    with pytest.raises(ValueError):
        validate_setting("enabled_assets", "LUNA")
    with pytest.raises(ValueError):
        validate_setting("private_key", "x")
    assert validate_setting("copy_max_trade_pct", "2,5%") == 2.5
    assert validate_setting("enabled_assets", "btc, eth") == ["BTC", "ETH"]

    config = cfg()
    session, engine = _seeded(config)
    engine.update_setting("copy_max_trade_pct", "2")
    engine.update_setting("enabled_assets", "BTC,ETH")
    engine.update_setting("copy_size_mode", "scale")
    engine.update_setting("copy_scale", "0.25")
    engine.update_setting("notify_fills", "нет")
    engine.ledger.close()

    restarted = build_engine(FakeSession(), config)
    assert restarted.cfg.copy_max_trade_pct == 2.0
    assert restarted.cfg.enabled_assets == ["BTC", "ETH"]
    assert restarted.cfg.copy_size_mode == "scale"
    assert restarted.cfg.copy_scale == 0.25 and restarted.cfg.copy_scale_auto is False
    assert restarted.cfg.notify_fills is False
    restarted.ledger.close()


def test_capital_adjustment_keeps_pnl_and_journal_exact():
    session, engine = _seeded()
    session.trades = [trade("0xb", outcome="Up", side="BUY", price="0.60", size="10", ts=1_000_101)]
    asyncio.run(engine._copy_wallet_tick())
    pnl_before = engine.portfolio.equity(engine.marks) - engine.portfolio.initial_cash
    engine.adjust_capital("500")
    assert engine.portfolio.initial_cash == D("1500")
    assert engine.portfolio.equity(engine.marks) - engine.portfolio.initial_cash == pnl_before
    assert engine.portfolio.realized == 0
    with pytest.raises(ValueError):
        engine.adjust_capital("-100000")
    check = engine.verify_accounting(full=True)
    assert check["ok"], check["problems"]
    assert check["by_op"]["CAPITAL"] == 1
    engine.ledger.close()


def test_latency_stages_are_recorded():
    session, engine = _seeded()
    session.trades = [trade("0xl", outcome="Up", side="BUY", price="0.60", size="5", ts=1_000_101)]
    asyncio.run(engine._copy_wallet_tick())
    row = engine.ledger.copies("paper")[-1]
    assert row["decision_at"] is not None and row["filled_at"] is not None
    sample = engine._copy_latency_samples[-1]
    assert {"detection", "decision", "execution", "total", "commit_ms"} <= set(sample)
    snap = engine.snapshot()["copy"]["latency_percentiles"]
    assert snap["commit_ms"]["p50"] is not None
    engine.ledger.close()


def test_merge_redeem_and_fees_flow_into_statistics():
    session, engine = _seeded()
    # Pair cost 0.55 + 0.40 = 0.95 < $1, so the merge realizes +0.05 per pair.
    engine._test_books["tok-Up"] = ([{"price": "0.55", "size": "100"}], [{"price": "0.55", "size": "100"}])
    session.trades = [
        trade("0xu", outcome="Up", side="BUY", price="0.55", size="5", ts=1_000_101),
        trade("0xd", outcome="Down", side="BUY", price="0.40", size="5", ts=1_000_102),
    ]
    asyncio.run(engine._copy_wallet_tick())
    session.activity = [
        activity("MERGE", tx="0xm", outcome="", size="2", ts=1_000_103),
        activity("REDEEM", tx="0xr", outcome="Up", size="3", payout="3", ts=1_000_104),
    ]
    asyncio.run(engine._copy_wallet_tick())
    stats = engine.statistics()
    assert stats["accounting_ok"]
    assert D(stats["realized"]) == engine.portfolio.realized
    assert set(stats["by_outcome"]) >= {"MERGE", "Up"}
    engine.ledger.close()


def test_position_waiting_for_official_result_is_not_a_warning():
    session, engine = _seeded()
    engine.running = True
    session.trades = [trade("0xw", outcome="Up", side="BUY", price="0.60", size="5", ts=1_000_101)]
    asyncio.run(engine._copy_wallet_tick())
    engine.verify_accounting()
    engine._clock = lambda: 1_000_400.0  # market ended, no book any more
    engine.mark_updated_at.clear()
    engine._copy_last_seen_at = 1_000_390.0
    health = engine.health()
    names = {c["name"]: c["status"] for c in health["components"]}
    assert names.get("settlement") == "waiting"
    assert "valuation" not in names
    assert health["status"] == "ok"
    engine.ledger.close()
