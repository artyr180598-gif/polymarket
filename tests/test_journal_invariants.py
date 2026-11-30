"""Financial journal and accounting invariants.

Every portfolio mutation writes an exact delta to the journal, committed with
the snapshot. Replaying the journal must reproduce the live state, and the
book-value identity must hold after every operation.
"""

from __future__ import annotations

import asyncio
import random
from decimal import Decimal

import pytest

from bot.accounting import Portfolio
from bot.journal import JournalReplay
from tests.copy_harness import SLUG, FakeSession, activity, build_engine, cfg, trade

D = Decimal
KW = dict(condition_id="c", asset="BTC", timeframe="5m")


def _replay(port: Portfolio, opening: dict) -> list[str]:
    replay = JournalReplay().extend([opening, *port.journal])
    return replay.compare(port)


def test_every_operation_keeps_invariants_and_replays_exactly():
    rnd = random.Random(20261130)
    port = Portfolio(initial_cash=D("4500"), cash=D("4500"))
    opening = port.opening_entry()
    slugs = [f"btc-updown-5m-{i}" for i in range(4)]
    for step in range(600):
        slug = rnd.choice(slugs)
        op = rnd.choice(["buy", "buy", "sell", "split", "merge", "redeem", "settle", "lock", "unlock", "income"])
        try:
            if op == "buy":
                port.buy_fill(slug=slug, outcome=rnd.choice(["Up", "Down"]),
                              shares=D(rnd.choice(["0.000001", "1", "5.37", "48.93", "250"])),
                              price=D(rnd.choice(["0.01", "0.37", "0.5", "0.99"])),
                              fee=D(rnd.choice(["0", "0.00001", "0.46695"])), **KW)
            elif op == "sell":
                book = port.markets.get(slug)
                lot = book.outcomes.get("Up") if book else None
                if lot and lot.shares > 0:
                    qty = rnd.choice([lot.shares, lot.shares / 3, D("0.5")])
                    port.sell_fill(slug=slug, outcome="Up", shares=min(qty, lot.shares),
                                   price=D(rnd.choice(["0.02", "0.6", "0.98"])), fee=D("0.0001"), **KW)
            elif op == "split":
                port.split(slug=slug, pairs=D(rnd.choice(["1", "3.333333", "10"])), outcomes=("Up", "Down"), **KW)
            elif op == "merge":
                book = port.markets.get(slug)
                if book:
                    pairs = min((lot.shares for lot in book.outcomes.values()), default=D(0))
                    if pairs > 0:
                        port.merge(slug, min(pairs, D(rnd.choice(["1", "2.5", "100"]))))
            elif op == "redeem":
                book = port.markets.get(slug)
                lot = book.outcomes.get("Down") if book else None
                if lot and lot.shares > 0:
                    port.redeem_outcome(slug, "Down", lot.shares, D(rnd.choice(["0", "1", "0.5"])))
            elif op == "settle":
                port.redeem(slug, rnd.choice(["Up", "Down"]))
            elif op == "lock":
                port.lock(f"o{step}", D("3.21"))
            elif op == "unlock":
                if port.locks:
                    port.unlock(rnd.choice(sorted(port.locks)))
            elif op == "income":
                port.credit_income("reward", D("0.01"))
        except ValueError:
            pass  # rejected operations must not change anything
        assert port.check_invariants() == [], (step, op)
    assert _replay(port, opening) == []


def test_closing_a_position_never_destroys_money():
    port = Portfolio(initial_cash=D("4500"), cash=D("4500"))
    opening = port.opening_entry()
    port.buy_fill(slug=SLUG, outcome="Up", shares=D("48.54"), price=D("0.74"), fee=D("0.46695"), **KW)
    port.sell_fill(slug=SLUG, outcome="Up", shares=D("20"), price=D("0.80"), fee=D("0.1"), **KW)
    port.sell_fill(slug=SLUG, outcome="Up", shares=D("28.54"), price=D("0.10"), fee=D("0.05"), **KW)
    book = port.markets[SLUG]
    assert book.lot("Up").shares == 0 and book.lot("Up").cost == 0 and book.lot("Up").fees == 0
    # Everything that left the account came back as cash or is in realized.
    assert port.cash == port.initial_cash + port.realized
    assert port.equity() == port.cash
    assert port.check_invariants() == []
    assert _replay(port, opening) == []


def test_dust_sweep_is_recorded_exactly():
    port = Portfolio(initial_cash=D("100"), cash=D("100"))
    opening = port.opening_entry()
    port.buy_fill(slug=SLUG, outcome="Up", shares=D("10.000001"), price=D("0.5"), fee=D("0"), **KW)
    port.sell_fill(slug=SLUG, outcome="Up", shares=D("10"), price=D("0.5"), fee=D("0"), **KW)
    assert port.markets[SLUG].lot("Up").shares == 0
    assert _replay(port, opening) == []


def test_tampered_snapshot_is_detected():
    port = Portfolio(initial_cash=D("100"), cash=D("100"))
    opening = port.opening_entry()
    port.buy_fill(slug=SLUG, outcome="Up", shares=D("10"), price=D("0.5"), fee=D("0"), **KW)
    port.cash += D("5")  # money from nowhere
    assert any("баланс не сходится" in p for p in port.check_invariants())
    assert any("деньги (свободные + в заявках)" in p for p in _replay(port, opening))


def test_duplicate_journal_entry_is_reported():
    port = Portfolio(initial_cash=D("100"), cash=D("100"))
    opening = port.opening_entry()
    port.buy_fill(slug=SLUG, outcome="Up", shares=D("1"), price=D("0.5"), fee=D("0"), **KW)
    entry = port.journal[0]
    replay = JournalReplay().extend([opening, entry, entry])
    assert any("дважды" in e for e in replay.errors)


def test_rejected_operation_writes_no_journal_entry():
    port = Portfolio(initial_cash=D("1"), cash=D("1"))
    with pytest.raises(ValueError):
        port.buy_fill(slug=SLUG, outcome="Up", shares=D("10"), price=D("0.5"), fee=D("0"), **KW)
    with pytest.raises(ValueError):
        port.sell_fill(slug=SLUG, outcome="Up", shares=D("1"), price=D("0.5"), fee=D("0"), **KW)
    assert port.journal == []
    assert port.cash == D("1")


def test_engine_commits_journal_with_snapshot_and_survives_restart():
    session = FakeSession()
    config = cfg()
    engine = build_engine(session, config)
    asyncio.run(engine._copy_wallet_tick())  # seed
    session.trades = [
        trade("0xb1", outcome="Up", side="BUY", price="0.60", size="10", ts=1_000_101),
        trade("0xb2", outcome="Down", side="BUY", price="0.40", size="10", ts=1_000_102),
    ]
    asyncio.run(engine._copy_wallet_tick())
    session.trades.append(trade("0xs1", outcome="Up", side="SELL", price="0.60", size="4", ts=1_000_103))
    session.activity = [activity("MERGE", tx="0xm", outcome="", size="6", ts=1_000_104)]
    asyncio.run(engine._copy_wallet_tick())
    session.activity.append(activity("REDEEM", tx="0xr", outcome="Down", size="4", payout="4", ts=1_000_105))
    asyncio.run(engine._copy_wallet_tick())
    assert engine.portfolio.journal == [], "every entry must be committed"
    check = engine.verify_accounting(full=True)
    assert check["ok"], check["problems"]
    ops = check["by_op"]
    assert ops["OPENING"] == 1 and ops["BUY"] == 2 and ops["SELL"] == 1
    assert ops["MERGE"] == 1 and ops["REDEEM"] == 1
    cash, realized = engine.portfolio.cash, engine.portfolio.realized
    engine.ledger.close()

    # Restart from the same database: state and journal still agree, and a
    # second OPENING is not written.
    restarted = build_engine(FakeSession(), config)
    assert restarted.portfolio.cash == cash and restarted.portfolio.realized == realized
    again = restarted.verify_accounting(full=True)
    assert again["ok"], again["problems"]
    assert again["by_op"]["OPENING"] == 1
    restarted.ledger.close()


def test_failed_snapshot_write_keeps_entries_for_the_next_commit():
    engine = build_engine(FakeSession())
    engine.portfolio.buy_fill(slug=SLUG, outcome="Up", shares=D("1"), price=D("0.5"), fee=D("0"), **KW)
    original = engine.ledger.save_portfolio

    def boom(*args, **kwargs):
        raise RuntimeError("disk full")

    engine.ledger.save_portfolio = boom  # type: ignore[method-assign]
    engine._persist(copy=False)
    assert len(engine.portfolio.journal) == 1
    engine.ledger.save_portfolio = original  # type: ignore[method-assign]
    engine._persist(copy=False)
    assert engine.portfolio.journal == []
    assert engine.verify_accounting(full=True)["ok"]
    engine.ledger.close()


def test_legacy_database_gets_a_non_destructive_opening_entry(tmp_path):
    from bot.engine import TradingEngine
    from bot.ledger import Ledger

    db = str(tmp_path / "legacy.db")
    port = Portfolio(initial_cash=D("4500"), cash=D("4000"), realized=D("-10"))
    port.markets[SLUG] = port.market(SLUG, "c", "BTC", "5m")
    lot = port.markets[SLUG].lot("Up")
    lot.shares, lot.cost = D("1000"), D("490")
    ledger = Ledger(db)
    ledger.save_portfolio("paper", {"portfolio": port.to_dict()})
    ledger.conn.execute("DELETE FROM journal")
    ledger.conn.commit()
    ledger.close()

    engine = TradingEngine(cfg(db_path=db))
    check = engine.verify_accounting(full=True)
    assert check["journal_entries"] == 1
    assert check["ok"], check["problems"]
    assert engine.portfolio.markets[SLUG].lot("Up").shares == D("1000")
    engine.ledger.close()


def test_legacy_state_that_breaks_the_identity_is_reported_not_rewritten(tmp_path):
    from bot.engine import TradingEngine
    from bot.ledger import Ledger

    db = str(tmp_path / "bad.db")
    port = Portfolio(initial_cash=D("4500"), cash=D("4600"))  # $100 out of nowhere
    ledger = Ledger(db)
    ledger.save_portfolio("paper", {"portfolio": port.to_dict()})
    ledger.close()
    engine = TradingEngine(cfg(db_path=db))
    check = engine.verify_accounting(full=True)
    assert not check["ok"]
    assert engine.portfolio.cash == D("4600"), "audit must never silently rewrite money"
    engine.ledger.close()


def test_order_churn_writes_no_journal_but_replay_still_matches():
    port = Portfolio(initial_cash=D("2500"), cash=D("2500"))
    opening = port.opening_entry()
    for i in range(1000):  # a maker placing and cancelling all day
        port.lock(f"o{i}", D("6.4"))
        if i % 3:
            port.unlock(f"o{i}")
    assert port.journal == [], "locks must not grow the journal"
    port.buy_fill(slug=SLUG, outcome="Up", shares=D("10"), price=D("0.64"), fee=D("0"), order_id="o0", **KW)
    assert port.check_invariants() == []
    assert len(port.journal) == 1
    assert _replay(port, opening) == []
    port.reserved += D("1")  # reserve not backed by locks
    assert any("резерв" in p for p in port.check_invariants())
