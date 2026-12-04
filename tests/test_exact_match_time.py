"""Paper fills use the exchange's exact match time when the stream saw the trade.

Production 04.12: the main account reported 3 "misses" of 4671 early ghost
releases. The tape stamps a trade with its block time (whole seconds,
0.3–1.8 s after the match), so a trade matched just before a bid existed, or
just after it was cancelled, looked like it hit the bid.
"""

from __future__ import annotations

import time
from decimal import Decimal as D

from bot.accounting import Portfolio
from bot.config import BotConfig
from bot.engine import TradingEngine
from bot.execution import PaperBroker
from bot.market_ws import MarketStream


def test_stream_remembers_the_exact_match_time():
    s = MarketStream()
    s.apply({"event_type": "last_trade_price", "asset_id": "up", "price": "0.4", "size": "5",
             "side": "SELL", "timestamp": "1796368890123", "transaction_hash": "0xABC"}, now=1796368890.2)
    # The other side of the same match comes as a second event: first one wins.
    s.apply({"event_type": "last_trade_price", "asset_id": "down", "price": "0.6", "size": "5",
             "side": "BUY", "timestamp": "1796368890999", "transaction_hash": "0xabc"}, now=1796368891.0)
    assert s.match_time("0xabc") == 1796368890.123
    assert s.match_time("0xAbC") == 1796368890.123
    assert s.match_time("0xdef") is None and s.match_time(None) is None


def _broker(placed_at: float) -> tuple[PaperBroker, str]:
    broker = PaperBroker(Portfolio(initial_cash=D("100"), cash=D("100")), latency_s=0.3)
    oid = broker.place(outcome="Up", token_id="up", price=D("0.40"), shares=D("5"),
                       best_ask=D("0.41"), bid_size_at_price=D("0"))
    broker.orders[oid].placed_at = placed_at
    return broker, oid


def test_a_trade_matched_before_the_bid_existed_does_not_fill_it():
    placed = 1_000_000.4                     # live from 1_000_000.7
    broker, oid = _broker(placed)
    # Matched at .2, before the bid; the tape would stamp it 1_000_001.
    assert broker.on_trade("up", D("0.40"), D("10"), "BUY", trade_ts=placed - 0.2, precise=True) == []
    assert broker.orders[oid].remaining == D("5")
    # Matched after the bid was live: fills.
    fills = broker.on_trade("up", D("0.40"), D("10"), "BUY", trade_ts=placed + 0.35, precise=True)
    assert sum(f.shares for f in fills) == D("5")


def test_without_the_stream_the_whole_second_rule_stays():
    placed = 1_000_000.4
    broker, oid = _broker(placed)
    assert broker.on_trade("up", D("0.40"), D("10"), "BUY", trade_ts=1_000_000.0) == []
    fills = broker.on_trade("up", D("0.40"), D("10"), "BUY", trade_ts=1_000_001.0)
    assert sum(f.shares for f in fills) == D("5")


def test_a_trade_matched_after_cancel_is_not_a_release_miss():
    broker, oid = _broker(1_000_000.0)
    broker.cancel(oid)
    assert broker.release_ghost(oid)
    order = broker.released[oid]
    order.cancel_ts = 1_000_050.6            # off the book from 1_000_050.9
    # Matched at .95, after our bid was gone; the tape stamp 1_000_050 alone
    # would count it as a fill the early release missed.
    broker.on_trade("up", D("0.40"), D("10"), "BUY", trade_ts=1_000_050.95, precise=True)
    assert broker.release_misses == 0 and oid in broker.released
    # Matched while the bid was still on the book: a real miss.
    broker.on_trade("up", D("0.40"), D("10"), "BUY", trade_ts=1_000_050.85, precise=True)
    assert broker.release_misses == 1 and oid not in broker.released
    assert broker.portfolio.cash == D("100")


def test_engine_takes_the_stream_time_for_a_tape_row(tmp_path):
    engine = TradingEngine(BotConfig(db_path=str(tmp_path / "m.db"), strategy="maker_ladder", bankroll_usd=150))
    try:
        now = time.time()
        engine.stream = MarketStream()
        oid = engine.paper.place(outcome="Up", token_id="up", price=D("0.40"), shares=D("5"),
                                 best_ask=None, bid_size_at_price=D("0"))
        engine.paper.orders[oid].placed_at = now
        whole = float(int(now) + 2)          # the tape's block time, after placement
        row = {"token_id": "up", "side": "BUY", "price": "0.40", "size": "10",
               "timestamp": whole, "transaction_hash": "0xfeed"}
        engine.stream.apply({"event_type": "last_trade_price", "asset_id": "up", "price": "0.40",
                             "size": "10", "side": "SELL", "timestamp": str(int((now - 0.5) * 1000)),
                             "transaction_hash": "0xFEED"}, now=now - 0.45)
        assert engine._absorb_print(None, row, fill=True) == [], "matched before the bid: no fill"
        row2 = dict(row, transaction_hash="0xbeef")   # the stream did not see this one
        assert sum(f.shares for f in engine._absorb_print(None, row2, fill=True)) == D("5")
    finally:
        engine.ledger.close()
