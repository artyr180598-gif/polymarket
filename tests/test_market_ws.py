"""Real-time order books from the public market WebSocket (formats verified live)."""

from __future__ import annotations

import asyncio
import time
from decimal import Decimal

from bot.config import BotConfig
from bot.engine import TradingEngine, Window
from bot.market_ws import MarketStream

UP, DOWN = "tok-up", "tok-down"


def _live(stream: MarketStream, tokens=(UP, DOWN)) -> None:
    stream.subscribed = frozenset(tokens)
    stream.connected = True
    stream.last_message_at = time.time()


def _snapshot(token, bids, asks, ts="1796077766736"):
    return {"event_type": "book", "asset_id": token, "timestamp": ts,
            "bids": [{"price": p, "size": s} for p, s in bids],
            "asks": [{"price": p, "size": s} for p, s in asks]}


def test_snapshot_then_deltas_build_the_book():
    stream = MarketStream()
    _live(stream)
    stream.apply(_snapshot(UP, [("0.50", "100"), ("0.49", "50")], [("0.52", "80")]))
    stream.apply({"event_type": "price_change", "timestamp": "1796077766746", "price_changes": [
        {"asset_id": UP, "price": "0.51", "size": "20", "side": "BUY"},
        {"asset_id": UP, "price": "0.49", "size": "0", "side": "BUY"},
        {"asset_id": UP, "price": "0.52", "size": "30", "side": "SELL"},
    ]})
    bids, asks = stream.book(UP)
    assert {b["price"]: b["size"] for b in bids} == {"0.50": "100", "0.51": "20"}
    assert {a["price"]: a["size"] for a in asks} == {"0.52": "30"}


def test_a_new_snapshot_replaces_the_book():
    stream = MarketStream()
    _live(stream)
    stream.apply(_snapshot(UP, [("0.50", "100")], [("0.52", "80")]))
    stream.apply([_snapshot(UP, [("0.40", "5")], [])])  # list payloads are accepted
    bids, asks = stream.book(UP)
    assert bids == [{"price": "0.40", "size": "5"}] and asks == []


def test_delta_before_snapshot_and_garbage_are_ignored():
    stream = MarketStream()
    _live(stream)
    stream.apply({"event_type": "price_change", "price_changes": [
        {"asset_id": UP, "price": "0.5", "size": "10", "side": "BUY"}]})
    assert stream.book(UP) is None
    stream.apply(_snapshot(UP, [("0.50", "1")], []))
    for junk in (None, "x", 5, {"event_type": "price_change", "price_changes": [None, {"asset_id": UP}]},
                 {"event_type": "price_change", "price_changes": [{"asset_id": UP, "price": "nan?", "size": "1", "side": "BUY"}]}):
        stream.apply(junk)
    bids, _ = stream.book(UP)
    assert bids == [{"price": "0.50", "size": "1"}]


def test_trades_are_recorded_from_the_taker_event():
    stream = MarketStream()
    stream.apply({"event_type": "last_trade_price", "asset_id": DOWN, "price": "0.999", "size": "1",
                  "side": "SELL", "timestamp": "1796077787588", "transaction_hash": "0x90"})
    trade = stream.trades[-1]
    assert trade["token"] == DOWN and trade["side"] == "SELL" and abs(trade["ts"] - 1796077787.588) < 1e-6


def test_stale_disconnected_or_unsubscribed_stream_returns_none():
    stream = MarketStream(stale_after_s=30)
    _live(stream, tokens=(UP,))
    stream.apply(_snapshot(UP, [("0.5", "1")], []))
    assert stream.book(UP) is not None
    assert stream.book(DOWN) is None
    stream.last_message_at = time.time() - 60
    assert stream.book(UP) is None
    _live(stream, tokens=(UP,))
    stream.connected = False
    assert stream.book(UP) is None


def test_set_tokens_requests_resubscription_only_on_change():
    stream = MarketStream()
    stream.set_tokens({UP, DOWN})
    assert stream._resubscribe.is_set()
    stream._resubscribe.clear()
    stream.set_tokens({DOWN, UP})
    assert not stream._resubscribe.is_set()


def _maker(tmp_path) -> TradingEngine:
    return TradingEngine(BotConfig(db_path=str(tmp_path / "m.db"), strategy="maker_ladder", bankroll_usd=2500))


def test_engine_reads_books_from_the_stream_and_falls_back_to_http(tmp_path):
    engine = _maker(tmp_path)
    try:
        assert engine.stream is not None
        _live(engine.stream)
        engine.stream.apply(_snapshot(UP, [("0.61", "10")], [("0.62", "5")]))
        calls = []

        class Session:
            def get(self, *a, **k):
                calls.append(a)
                raise RuntimeError("http must not be used while the stream is live")

        engine._session = Session()
        bids, asks = asyncio.run(engine._book(UP))
        assert bids == [{"price": "0.61", "size": "10"}] and not calls
        assert engine._loop_interval() == 0.5
        engine.stream.connected = False
        assert engine._loop_interval() == 2.0
        try:
            asyncio.run(engine._book(UP))
        except RuntimeError:
            pass
        assert calls, "a dead stream falls back to HTTP"
    finally:
        engine.ledger.close()


def test_next_windows_are_subscribed_ahead(tmp_path):
    engine = _maker(tmp_path)
    try:
        for slug, tokens in (("btc-updown-5m-1", {"Up": "a", "Down": "b"}),
                             ("btc-updown-5m-2", {"Up": "c", "Down": "d"})):
            engine.windows[slug] = Window(slug=slug, asset="BTC", timeframe="5m", condition_id="c",
                                          tokens=tokens, start_ts=0, end_ts=0, tick=Decimal("0.01"),
                                          min_shares=Decimal("5"), fee_rate=Decimal("0"), fee_exponent=Decimal("1"))
        engine.windows["btc-updown-5m-1"].resolved = True
        engine._sync_stream_tokens()
        assert engine.stream.wanted == frozenset({"c", "d"})
    finally:
        engine.ledger.close()


def test_copy_strategy_has_no_stream(tmp_path):
    engine = TradingEngine(BotConfig(db_path=str(tmp_path / "c.db"), copy_import_positions=False))
    try:
        assert engine.stream is None and engine._loop_interval() == 2.0
    finally:
        engine.ledger.close()


def test_tape_page_retries_once_and_stays_quiet_on_recovery(tmp_path):
    from tests.copy_harness import _Context  # noqa: F401  (shape reference)

    engine = _maker(tmp_path)
    try:
        calls = []

        class Resp:
            def __init__(self, status):
                self.status = status

            async def json(self, content_type=None):
                return {"data": []}

        class Ctx:
            def __init__(self, status):
                self.status = status

            async def __aenter__(self):
                return Resp(self.status)

            async def __aexit__(self, *exc):
                return False

        class Session:
            def __init__(self, statuses):
                self.statuses = list(statuses)

            def get(self, url, params=None):
                calls.append(url)
                return Ctx(self.statuses.pop(0))

        engine._session = Session([500, 200])
        assert asyncio.run(engine._tape_page({}, "0xabc")) == {"data": []}
        assert len(calls) == 2 and engine._error_times == []
        engine._session = Session([500, 500])
        assert asyncio.run(engine._tape_page({}, "0xabc")) is None
        assert len(engine._error_times) == 1
    finally:
        engine.ledger.close()


def test_first_occurrence_is_reported_even_right_after_boot(tmp_path, monkeypatch):
    engine = _maker(tmp_path)
    try:
        monkeypatch.setattr(time, "monotonic", lambda: 5.0)  # host booted 5 s ago
        engine._note_once("k", "ERROR", "first", 60)
        engine._note_once("k", "ERROR", "second", 60)
        assert len(engine._error_times) == 1
    finally:
        engine.ledger.close()
