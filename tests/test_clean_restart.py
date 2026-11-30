"""The production clean restart: old history → PAPER_RESET_ID → fresh $2,500 account."""

from __future__ import annotations

import asyncio
import glob
import sqlite3
from decimal import Decimal

from bot.config import BotConfig
from bot.engine import TradingEngine
from tests.copy_harness import FakeSession, build_engine, cfg, trade


def test_reset_with_backup_starts_a_clean_account_with_the_new_bankroll(tmp_path):
    db = str(tmp_path / "polybot.db")
    old = build_engine(FakeSession(), cfg(db_path=db, bankroll_usd=4500, copy_size_mode="scale", copy_scale=0.1),
                       min_shares="5")
    session = old._session
    asyncio.run(old._copy_wallet_tick())
    for i in range(3):  # leaves a waiting aggregation bucket
        session.trades.append(trade(f"0xq{i}", outcome="Up", side="BUY", price="0.60", size="10", ts=1_000_060 + i))
    session.trades.append(trade("0xbig", outcome="Up", side="BUY", price="0.60", size="100", ts=1_000_070))
    asyncio.run(old._copy_wallet_tick())
    assert old.portfolio.cash < Decimal("4500")
    assert old.aggregator.buckets
    old.ledger.close()

    fresh = TradingEngine(BotConfig(db_path=db, bankroll_usd=2500, paper_reset_id="reset-2026-11-30-v2",
                                    copy_import_positions=False))
    try:
        assert fresh.portfolio.initial_cash == Decimal("2500")
        assert fresh.portfolio.cash == Decimal("2500")
        assert fresh.portfolio.markets == {}
        assert fresh.aggregator.buckets == []
        assert fresh.copy.jobs == []
        assert fresh.ledger.copies("paper") == []
        assert fresh.ledger.events("paper") == []
        check = fresh.verify_accounting(full=True)
        assert check["ok"], check["problems"]
        assert check["journal_entries"] == 1 and check["by_op"] == {"OPENING": 1}
        backups = glob.glob(db + ".pre-reset-*.sqlite3")
        assert len(backups) == 1
        conn = sqlite3.connect(backups[0])
        assert conn.execute("SELECT COUNT(*) FROM copies").fetchone()[0] >= 1
        conn.close()
    finally:
        fresh.ledger.close()

    # The same reset id on the next deploy must not erase the new history.
    again = TradingEngine(BotConfig(db_path=db, bankroll_usd=2500, paper_reset_id="reset-2026-11-30-v2",
                                    copy_import_positions=False))
    try:
        assert again.verify_accounting(full=True)["by_op"] == {"OPENING": 1}
        assert len(glob.glob(db + ".pre-reset-*.sqlite3")) == 1
    finally:
        again.ledger.close()


def test_failed_backup_keeps_history_and_does_not_crash(tmp_path, monkeypatch):
    from bot.ledger import Ledger

    db = str(tmp_path / "polybot.db")
    old = TradingEngine(BotConfig(db_path=db, bankroll_usd=4500, copy_import_positions=False))
    old.portfolio.cash = Decimal("4400")
    old.portfolio.initial_cash = Decimal("4400")
    old._persist(copy=False)
    old.ledger.close()

    def no_space(self, reset_id):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(Ledger, "backup_and_reset_paper_history", no_space)
    engine = TradingEngine(BotConfig(db_path=db, bankroll_usd=2500, paper_reset_id="r2",
                                     copy_import_positions=False))
    try:
        assert engine.portfolio.cash == Decimal("4400"), "history must be untouched"
        assert "No space" in engine._reset_error
    finally:
        engine.ledger.close()
