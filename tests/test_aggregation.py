"""Small-trade aggregation: combine compatible below-minimum fills, keep attribution."""

from __future__ import annotations

import asyncio
import random
from decimal import Decimal

from bot.aggregator import allocate
from tests.copy_harness import SLUG, FakeSession, activity, build_engine, cfg, trade

D = Decimal


def test_allocate_sums_exactly_and_never_exceeds_targets():
    rnd = random.Random(7)
    for _ in range(500):
        targets = [D(str(round(rnd.uniform(0.001, 9), 6))) for _ in range(rnd.randint(1, 12))]
        total = sum(targets)
        got = (total * D(str(rnd.uniform(0.1, 1)))).quantize(D("0.01"), rounding="ROUND_DOWN")
        cost = (got * D("0.53")).quantize(D("0.000001"))
        fee = (got * D("0.0123")).quantize(D("0.000001"))
        parts = allocate(targets, got, cost, fee)
        assert sum(p[0] for p in parts) == got
        assert sum(p[1] for p in parts) == cost
        assert sum(p[2] for p in parts) == fee
        assert all(p[0] >= 0 and p[1] >= 0 and p[2] >= 0 for p in parts)
        for (shares, _c, _f), target in zip(parts[:-1], targets[:-1]):
            assert shares <= target


class Clock:
    def __init__(self, now: float) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def _engine(**overrides):
    session = FakeSession()
    clock = Clock(1_000_051.0)
    params = dict(copy_size_mode="scale", copy_scale=0.1, copy_max_trade_pct=0,
                  copy_max_market_pct=0, copy_max_exposure_pct=0)
    params.update(overrides)
    engine = build_engine(session, cfg(**params), min_shares="5")
    engine._clock = clock
    asyncio.run(engine._copy_wallet_tick())  # seed
    return session, engine, clock


def _buys(session, n, *, start=0, size="10", price="0.60", outcome="Up"):
    for i in range(start, start + n):
        session.trades.append(
            trade(f"0xs{i:03d}", outcome=outcome, side="BUY", price=price, size=size, ts=1_000_060 + i)
        )


def test_five_small_buys_become_one_order_with_per_event_attribution():
    session, engine, _ = _engine()
    _buys(session, 5)  # 10 × 0.1 = 1 share each, minimum 5
    asyncio.run(engine._copy_wallet_tick())
    lot = engine.portfolio.markets[SLUG].lot("Up")
    assert lot.shares == D("5")
    rows = engine.ledger.copies("paper")
    assert len(rows) == 5
    assert {r["status"] for r in rows} == {"FILLED"}
    assert all("aggregated agg-" in r["reason"] for r in rows)
    assert {D(r["our_size"]) for r in rows} == {D("1")}
    assert sum(D(r["our_size"]) * D(r["our_price"]) for r in rows) == lot.cost
    assert len({r["event_id"] for r in rows}) == 5
    batch = {e["batch_id"] for e in engine.ledger.events("paper")}
    assert len(batch) == 1 and next(iter(batch)).startswith("agg-")
    assert {e["status"] for e in engine.ledger.events("paper")} == {"EXECUTED"}
    fills = engine.ledger.fills("paper")
    assert len(fills) == 1 and fills[0]["order_id"].startswith("agg-")
    assert engine.verify_accounting(full=True)["ok"]
    engine.ledger.close()


def test_events_wait_as_queued_until_the_minimum_is_reached():
    session, engine, _ = _engine()
    _buys(session, 3)
    asyncio.run(engine._copy_wallet_tick())
    assert SLUG not in engine.portfolio.markets or engine.portfolio.markets[SLUG].open_shares() == 0
    assert {e["status"] for e in engine.ledger.events("paper")} == {"QUEUED"}
    assert engine.ledger.copies("paper") == []
    _buys(session, 2, start=3)
    asyncio.run(engine._copy_wallet_tick())
    assert engine.portfolio.markets[SLUG].lot("Up").shares == D("5")
    engine.ledger.close()


def test_incompatible_prices_are_never_combined():
    session, engine, _ = _engine()
    _buys(session, 3, price="0.60")
    _buys(session, 3, start=3, price="0.20")  # 0.40 away from the first bucket
    asyncio.run(engine._copy_wallet_tick())
    assert len(engine.aggregator.buckets) == 2
    assert all(len(b.members) == 3 for b in engine.aggregator.buckets)
    engine.ledger.close()


def test_expired_bucket_skips_every_member_with_a_reason():
    session, engine, clock = _engine()
    _buys(session, 2)
    asyncio.run(engine._copy_wallet_tick())
    clock.now += 31
    asyncio.run(engine._copy_wallet_tick())
    rows = engine.ledger.copies("paper")
    assert len(rows) == 2
    assert all(r["status"] == "SKIPPED" for r in rows)
    assert all(r["reason"] == "aggregate below minimum after 30s" for r in rows)
    assert engine.aggregator.buckets == []
    assert engine.portfolio.cash == D("1000")
    engine.ledger.close()


def test_bucket_survives_restart_and_completes_once():
    session, engine, _ = _engine()
    config = engine.cfg
    _buys(session, 3)
    asyncio.run(engine._copy_wallet_tick())
    engine.ledger.close()

    restarted = build_engine(session, config, min_shares="5")
    restarted._clock = Clock(1_000_052.0)
    assert len(restarted.aggregator.buckets) == 1
    assert len(restarted.aggregator.buckets[0].members) == 3
    assert restarted.copy.jobs == [] or all(j.done for j in restarted.copy.jobs)
    _buys(session, 2, start=3)
    asyncio.run(restarted._copy_wallet_tick())
    asyncio.run(restarted._copy_wallet_tick())
    assert restarted.portfolio.markets[SLUG].lot("Up").shares == D("5")
    assert len(restarted.ledger.copies("paper")) == 5
    assert restarted.verify_accounting(full=True)["ok"]
    restarted.ledger.close()


def test_wallet_sell_settles_a_pending_buy_bucket_first():
    session, engine, _ = _engine()
    _buys(session, 2)  # 2 shares target, below 5
    asyncio.run(engine._copy_wallet_tick())
    session.trades.append(trade("0xsell", outcome="Up", side="SELL", price="0.60", size="20", ts=1_000_090))
    asyncio.run(engine._copy_wallet_tick())
    rows = {r["tx"]: r for r in engine.ledger.copies("paper")}
    assert rows["0xs000"]["reason"] == "superseded by opposite wallet action"
    assert rows["0xs001"]["status"] == "SKIPPED"
    assert engine.aggregator.buckets == []
    engine.ledger.close()


def test_merge_settles_buckets_of_that_market_first():
    session, engine, _ = _engine()
    _buys(session, 6)  # 6 shares: executes at once
    asyncio.run(engine._copy_wallet_tick())
    _buys(session, 2, start=6, outcome="Down", price="0.40")
    asyncio.run(engine._copy_wallet_tick())
    assert len(engine.aggregator.buckets) == 1
    session.activity = [activity("MERGE", tx="0xm", outcome="", size="10", ts=1_000_095)]
    asyncio.run(engine._copy_wallet_tick())
    assert engine.aggregator.buckets == []
    engine.ledger.close()


def test_short_book_makes_every_member_partial_in_proportion():
    session, engine, _ = _engine(min_merge_shares=1.0)
    engine._test_books["tok-Up"] = ([{"price": "0.60", "size": "100"}], [{"price": "0.60", "size": "5"}])
    _buys(session, 4, size="20")  # 4 × 2 = 8 shares wanted, book has 5
    asyncio.run(engine._copy_wallet_tick())
    rows = engine.ledger.copies("paper")
    assert {r["status"] for r in rows} == {"PARTIAL"}
    assert sum(D(r["our_size"]) for r in rows) == D("5")
    assert all(D(r["our_size"]) <= D(r["scaled_size"]) for r in rows)
    assert engine.verify_accounting(full=True)["ok"]
    engine.ledger.close()


def test_exact_mode_never_aggregates():
    session = FakeSession()
    engine = build_engine(session, cfg(copy_size_mode="exact"), min_shares="5")
    asyncio.run(engine._copy_wallet_tick())
    session.trades = [trade("0xtiny", outcome="Up", side="BUY", price="0.60", size="2", ts=1_000_061)]
    asyncio.run(engine._copy_wallet_tick())
    assert engine.aggregator.buckets == []
    assert engine.ledger.copies("paper")[-1]["reason"] == "below minimum"
    engine.ledger.close()


def test_pause_skips_waiting_buckets_explicitly():
    session, engine, _ = _engine()
    _buys(session, 2)
    asyncio.run(engine._copy_wallet_tick())
    engine.paused = True
    asyncio.run(engine._copy_wallet_tick())
    rows = engine.ledger.copies("paper")
    assert len(rows) == 2 and all(r["reason"] == "paused" for r in rows)
    engine.ledger.close()


def test_real_mo_money_burst_shape_recovers_most_small_fills():
    """Sizes drawn from the live @mo-money tape (median 20 shares) at scale 0.098.

    Without aggregation 69% of those fills were dropped as below minimum.
    """
    session, engine, _ = _engine(copy_scale=0.098)
    sizes = ["20", "13.5", "25", "8", "40", "17", "22.3", "11", "30", "19", "26", "9.6"]
    for i, size in enumerate(sizes):
        session.trades.append(trade(f"0xr{i}", outcome="Up", side="BUY", price="0.60", size=size,
                                    ts=1_000_060 + i))
    asyncio.run(engine._copy_wallet_tick())
    rows = engine.ledger.copies("paper")
    filled = [r for r in rows if r["status"] in ("FILLED", "PARTIAL")]
    queued = sum(len(b.members) for b in engine.aggregator.buckets)
    assert len(filled) + queued == len(sizes)
    assert len(filled) >= 9
    assert engine.verify_accounting(full=True)["ok"]
    engine.ledger.close()
