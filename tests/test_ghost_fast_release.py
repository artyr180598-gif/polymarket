"""Paper: a cancelled bid is freed at once only when the trade stream proves it could not fill."""

from __future__ import annotations

import time
from decimal import Decimal as D

from bot.config import BotConfig
from bot.engine import TradingEngine, Window
from bot.market_ws import MarketStream

UP, DOWN = "tok-up", "tok-down"


def _stream(now: float, covered: float) -> MarketStream:
    s = MarketStream()
    s.connected = True
    s.subscribed = frozenset({UP, DOWN})
    s.covered_since = {UP: covered, DOWN: covered}
    s.last_message_at = now
    return s


def _trade(s: MarketStream, token: str, price: str, at: float) -> None:
    s.trades.append({"token": token, "price": price, "size": "10", "side": "SELL", "ts": at, "received_at": at})


def test_quiet_stream_proves_no_fill():
    now = time.time()
    s = _stream(now, now - 100)
    _trade(s, UP, "0.50", now - 20)          # above our 45¢ bid: cannot fill it
    _trade(s, DOWN, "0.40", now - 15)        # other side far below 1 − 0.45
    assert s.no_fill_possible(UP, DOWN, D("0.45"), now - 30, now)


def test_any_possible_match_keeps_the_ghost():
    now = time.time()
    s = _stream(now, now - 100)
    _trade(s, UP, "0.45", now - 10)          # sale at our price
    assert not s.no_fill_possible(UP, DOWN, D("0.45"), now - 30, now)
    s = _stream(now, now - 100)
    _trade(s, UP, "0.46", now - 10)          # within the 2¢ safety margin
    assert not s.no_fill_possible(UP, DOWN, D("0.45"), now - 30, now)
    s = _stream(now, now - 100)
    _trade(s, DOWN, "0.54", now - 10)        # buy of the other side ≈ 1 − 0.45
    assert not s.no_fill_possible(UP, DOWN, D("0.45"), now - 30, now)


def test_gaps_and_stale_stream_keep_the_old_rule():
    now = time.time()
    assert not _stream(now, now - 10).no_fill_possible(UP, DOWN, D("0.45"), now - 30, now), "reconnected after placement"
    s = _stream(now, now - 100)
    s.connected = False
    assert not s.no_fill_possible(UP, DOWN, D("0.45"), now - 30, now)
    s = _stream(now, now - 100)
    s.last_message_at = now - 120
    assert not s.no_fill_possible(UP, DOWN, D("0.45"), now - 30, now)
    s = _stream(now, now - 100)
    s.subscribed = frozenset({UP})
    assert not s.no_fill_possible(UP, DOWN, D("0.45"), now - 30, now)


def test_engine_frees_only_provably_dead_ghosts(tmp_path):
    engine = TradingEngine(BotConfig(db_path=str(tmp_path / "m.db"), strategy="maker_ladder", bankroll_usd=150))
    try:
        now = time.time()
        engine.stream = _stream(now, now - 300)
        window = Window(slug="btc-updown-5m-1", asset="BTC", timeframe="5m", condition_id="c",
                        tokens={"Up": UP, "Down": DOWN}, start_ts=now - 100, end_ts=now + 200,
                        tick=D("0.01"), min_shares=D("5"), fee_rate=D("0"), fee_exponent=D("1"))
        quiet = engine.paper.place(outcome="Up", token_id=UP, price=D("0.45"), shares=D("10"), best_ask=None, bid_size_at_price=D("0"))
        busy = engine.paper.place(outcome="Down", token_id=DOWN, price=D("0.40"), shares=D("10"), best_ask=None, bid_size_at_price=D("0"))
        fresh = engine.paper.place(outcome="Up", token_id=UP, price=D("0.30"), shares=D("10"), best_ask=None, bid_size_at_price=D("0"))
        for oid in (quiet, busy, fresh):
            engine.paper.orders[oid].placed_at = now - 60
            engine.paper.cancel(oid)
        engine.paper.ghosts[quiet].cancel_ts = now - 10
        engine.paper.ghosts[busy].cancel_ts = now - 10
        engine.paper.ghosts[fresh].cancel_ts = now - 1          # too recent: an event may be in flight
        _trade(engine.stream, DOWN, "0.39", now - 30)           # could have filled the Down bid
        reserved = engine.portfolio.reserved
        assert engine._release_quiet_ghosts(window) == 1
        assert quiet not in engine.paper.ghosts and busy in engine.paper.ghosts and fresh in engine.paper.ghosts
        assert engine.portfolio.reserved == reserved - D("4.5")
        assert engine.verify_accounting(full=True)["ok"]
    finally:
        engine.ledger.close()


def test_a_print_after_an_early_release_is_counted_as_a_miss():
    from decimal import Decimal as D
    from bot.accounting import Portfolio
    from bot.execution import PaperBroker

    broker = PaperBroker(Portfolio(initial_cash=D("100"), cash=D("100")), latency_s=0.3)
    oid = broker.place(outcome="Up", token_id="up", price=D("0.40"), shares=D("5"),
                       best_ask=D("0.41"), bid_size_at_price=D("0"))
    broker.orders[oid].placed_at -= 10      # it rested for 10 s
    broker.cancel(oid)
    assert broker.release_ghost(oid)
    order = broker.released[oid]
    order.cancel_ts = float(int(order.cancel_ts))
    # A print above our price could not have filled us: not a miss.
    broker.on_trade("up", D("0.45"), D("10"), "BUY", trade_ts=order.cancel_ts - 2)
    assert broker.release_misses == 0
    # One at our price, while the order was live: the stream missed it.
    broker.on_trade("up", D("0.40"), D("10"), "BUY", trade_ts=order.cancel_ts - 2)
    assert broker.release_misses == 1 and oid not in broker.released
    assert broker.portfolio.cash == D("100"), "nothing booked, cash stays free"


def test_a_print_that_could_not_fill_the_cautious_account_is_not_a_miss():
    """Production 03.12: the cautious account reported 1 miss of 466 for a
    print the account's own fill rule would never have booked."""
    from decimal import Decimal as D
    from bot.accounting import Portfolio
    from bot.execution import PaperBroker

    broker = PaperBroker(Portfolio(initial_cash=D("100"), cash=D("100")), latency_s=0.3, trade_through=False)
    oid = broker.place(outcome="Up", token_id="up", price=D("0.40"), shares=D("5"),
                       best_ask=D("0.41"), bid_size_at_price=D("20"))
    broker.orders[oid].placed_at -= 10
    broker.cancel(oid)
    assert broker.release_ghost(oid)
    order = broker.released[oid]
    order.cancel_ts = float(int(order.cancel_ts))
    t = order.cancel_ts - 2
    broker.on_trade("up", D("0.38"), D("50"), "BUY", trade_ts=t)   # below us: strict rule never fills
    broker.on_trade("up", D("0.40"), D("50"), "SELL", trade_ts=t)  # someone bought from the ask
    broker.on_trade("up", D("0.40"), D("15"), "BUY", trade_ts=t)   # eaten by the 20 shares ahead of us
    assert broker.release_misses == 0 and oid in broker.released
    broker.on_trade("up", D("0.40"), D("10"), "BUY", trade_ts=t)   # reaches us: this one is a miss
    assert broker.release_misses == 1 and oid not in broker.released
    assert broker.portfolio.cash == D("100")


def test_the_main_account_counts_a_sale_below_its_bid_as_a_miss():
    from decimal import Decimal as D
    from bot.accounting import Portfolio
    from bot.execution import PaperBroker

    broker = PaperBroker(Portfolio(initial_cash=D("100"), cash=D("100")), latency_s=0.3, trade_through=True)
    oid = broker.place(outcome="Up", token_id="up", price=D("0.40"), shares=D("5"),
                       best_ask=D("0.41"), bid_size_at_price=D("20"))
    broker.orders[oid].placed_at -= 10
    broker.cancel(oid)
    assert broker.release_ghost(oid)
    order = broker.released[oid]
    order.cancel_ts = float(int(order.cancel_ts))
    broker.on_trade("up", D("0.38"), D("5"), "BUY", trade_ts=order.cancel_ts - 2)
    assert broker.release_misses == 1
