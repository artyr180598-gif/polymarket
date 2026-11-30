"""Copy event inbox: one durable row and one final fate per source event."""

from __future__ import annotations

import asyncio
from decimal import Decimal

from tests.copy_harness import FakeSession, activity, build_engine, cfg, trade


def _seeded(session: FakeSession, config=None):
    engine = build_engine(session, config)
    asyncio.run(engine._copy_wallet_tick())  # empty history becomes the seed
    return engine


def test_every_observed_event_gets_exactly_one_row_and_a_final_fate():
    session = FakeSession()
    engine = _seeded(session)
    session.trades = [
        trade("0xa", outcome="Up", side="BUY", price="0.60", size="10", ts=1_000_101),
        trade("0xb", outcome="Up", side="SELL", price="0.60", size="50", ts=1_000_102),
        trade("0xc", outcome="Up", side="BUY", price="0.10", size="10", ts=1_000_103),  # far from book
    ]
    asyncio.run(engine._copy_wallet_tick())
    rows = {row["tx"]: row for row in engine.ledger.events("paper")}
    assert set(rows) == {"0xa", "0xb", "0xc"}
    assert rows["0xa"]["status"] == "EXECUTED"
    assert rows["0xb"]["status"] == "SKIPPED"  # exact mode, holds 10 of 50
    assert rows["0xc"]["status"] == "SKIPPED"
    assert "slip" in rows["0xc"]["reason"] or "book" in rows["0xc"]["reason"]
    assert engine.ledger.event_fates("paper") == {"EXECUTED": 1, "SKIPPED": 2}
    engine.ledger.close()


def test_one_hundred_identical_polls_execute_once():
    session = FakeSession()
    engine = _seeded(session)
    session.trades = [trade("0xdup", outcome="Up", side="BUY", price="0.60", size="10", ts=1_000_101)]
    for _ in range(100):
        asyncio.run(engine._copy_wallet_tick())
    assert engine.portfolio.markets["btc-updown-5m-1700000000"].lot("Up").shares == Decimal("10")
    assert len(engine.ledger.events("paper")) == 1
    assert len([r for r in engine.ledger.copies("paper") if r["status"] == "FILLED"]) == 1
    assert engine.verify_accounting(full=True)["ok"]
    engine.ledger.close()


def test_two_identical_fills_in_one_page_are_two_events():
    session = FakeSession()
    engine = _seeded(session)
    row = trade("0xsame", outcome="Up", side="BUY", price="0.60", size="5", ts=1_000_101)
    session.trades = [dict(row), dict(row)]
    asyncio.run(engine._copy_wallet_tick())
    asyncio.run(engine._copy_wallet_tick())
    assert engine.portfolio.markets["btc-updown-5m-1700000000"].lot("Up").shares == Decimal("10")
    assert len(engine.ledger.events("paper")) == 2
    engine.ledger.close()


def test_restart_with_a_stale_copy_blob_never_replays_an_executed_event():
    session = FakeSession()
    config = cfg()
    engine = _seeded(session, config)
    session.trades = [trade("0xonce", outcome="Up", side="BUY", price="0.60", size="10", ts=1_000_101)]
    asyncio.run(engine._copy_wallet_tick())
    # Simulate a crash before the 20 s blob flush: drop the blob's seen ids.
    stored = engine.ledger.load_copy("paper")
    stored["seen_tx"] = []
    stored["applied"] = []
    engine.ledger.save_copy("paper", stored)
    engine.ledger.close()

    restarted = build_engine(session, config)
    asyncio.run(restarted._copy_wallet_tick())
    asyncio.run(restarted._copy_wallet_tick())
    lot = restarted.portfolio.markets["btc-updown-5m-1700000000"].lot("Up")
    assert lot.shares == Decimal("10"), "the inbox must stop the replay"
    restarted.ledger.close()


def test_restart_during_processing_executes_the_pending_event_once():
    session = FakeSession()
    config = cfg()
    engine = _seeded(session, config)
    engine.paused = False
    session.trades = [trade("0xmid", outcome="Up", side="BUY", price="0.60", size="10", ts=1_000_101)]

    async def crash(job, now):  # noqa: ANN001
        raise SystemExit("process killed after observation, before execution")

    engine._execute_copy = crash  # type: ignore[method-assign]
    try:
        asyncio.run(engine._copy_wallet_tick())
    except SystemExit:
        pass
    assert engine.ledger.events("paper")[0]["status"] == "PENDING"
    engine.ledger.close()

    restarted = build_engine(session, config)
    assert len(restarted.copy.jobs) == 1, "the observed event is restored from the durable queue"
    asyncio.run(restarted._copy_wallet_tick())
    asyncio.run(restarted._copy_wallet_tick())
    assert restarted.portfolio.markets["btc-updown-5m-1700000000"].lot("Up").shares == Decimal("10")
    assert restarted.ledger.events("paper")[0]["status"] == "EXECUTED"
    restarted.ledger.close()


def test_ordinary_ticks_do_not_rewrite_the_copy_blob():
    session = FakeSession()
    engine = _seeded(session)
    writes = []
    original = engine.ledger.save_copy_checkpoint

    def spy(mode, portfolio, copy, pending, **kwargs):  # noqa: ANN001
        writes.append(copy is not None)
        return original(mode, portfolio, copy, pending, **kwargs)

    engine.ledger.save_copy_checkpoint = spy  # type: ignore[method-assign]
    for index in range(5):
        session.trades.append(
            trade(f"0x{index}", outcome="Up", side="BUY", price="0.60", size="5", ts=1_000_101 + index)
        )
        asyncio.run(engine._copy_wallet_tick())
    assert writes and not any(writes), writes
    engine.ledger.close()


def test_merge_and_redeem_fates_are_recorded():
    session = FakeSession()
    engine = _seeded(session)
    session.trades = [
        trade("0xu", outcome="Up", side="BUY", price="0.60", size="5", ts=1_000_101),
        trade("0xd", outcome="Down", side="BUY", price="0.40", size="5", ts=1_000_102),
    ]
    asyncio.run(engine._copy_wallet_tick())
    session.activity = [
        activity("MERGE", tx="0xm", outcome="", size="2", ts=1_000_103),
        activity("REDEEM", tx="0xr", outcome="Up", size="3", payout="3", ts=1_000_104),
    ]
    asyncio.run(engine._copy_wallet_tick())
    fates = {row["tx"]: row["status"] for row in engine.ledger.events("paper")}
    assert fates == {"0xu": "EXECUTED", "0xd": "EXECUTED", "0xm": "EXECUTED", "0xr": "EXECUTED"}
    assert engine.verify_accounting(full=True)["ok"]
    engine.ledger.close()
