"""Open bets: one short block per market, refreshed in the chat by itself."""

from __future__ import annotations

import asyncio
import time
from decimal import Decimal as D

from bot import tg_views as v
from bot.config import BotConfig
from bot.engine import TradingEngine
from bot.telegram_ctl import TelegramController

SLUG = "btc-updown-5m-1796309100"


def _row(outcome, shares, avg, estimate, source="best_bid", ended=False):
    return {"slug": SLUG, "outcome": outcome, "shares": shares, "avg_price": avg, "estimate": estimate,
            "mark_source": source, "ended": ended}


def test_one_block_per_market_with_both_sides_and_the_sum():
    text, kb = v.positions([_row("Down", "10", "0.45", "-1.20"), _row("Up", "15", "0.52", "2.05")], 0)
    assert "сейчас <b>+$0.85</b>" in text
    assert "Вверх 15 шт по 52¢ · Вниз 10 шт по 45¢" in text, "Up first, both sides on one line"
    assert "🟢" in text and text.count(v.market_name(SLUG)) == 1
    assert len(text) < 600


def test_loss_rough_price_and_finished_market():
    text, _ = v.positions([_row("Up", "5", "0.60", "-0.40", source="cached_bid")], 0)
    assert "🔴" in text and "сейчас −$0.40 ≈" in text
    text, _ = v.positions([_row("Up", "5", "0.60", "2.00", ended=True)], 0)
    assert "ждём итог" in text


def test_empty_screen_still_has_refresh():
    text, kb = v.positions([], 0)
    assert "ничего не куплено" in text
    assert any(b["callback_data"] == "pos:0" for r in kb["inline_keyboard"] for b in r)


class _Ctl(TelegramController):
    def __init__(self, engine):
        super().__init__(engine)
        self.sent = []

    async def send(self, text, keyboard=None, *, edit_id=None, html=True):
        self.sent.append((text, edit_id))

    async def _answer(self, *a, **k):
        pass


def test_open_bets_screen_refreshes_itself_until_another_button(tmp_path):
    engine = TradingEngine(BotConfig(db_path=str(tmp_path / "m.db"), strategy="maker_ladder"))
    try:
        engine.portfolio.buy_fill(slug=SLUG, condition_id="c", asset="BTC", timeframe="5m",
                                  outcome="Up", shares=D("10"), price=D("0.40"), fee=D("0"))
        engine._set_mark(SLUG, "Up", D("0.40"))
        ctl = _Ctl(engine)
        ctl.chat_id = "1"
        cb = {"callback_query": {"id": "q", "data": "pos:0", "message": {"message_id": 7, "chat": {"id": 1}}}}
        asyncio.run(ctl._dispatch(cb))
        assert ctl._auto and ctl._auto["message_id"] == 7
        assert "обновляется само" in ctl.sent[-1][0]

        asyncio.run(ctl._auto_refresh_once())
        assert len(ctl.sent) == 1, "nothing moved: no extra edit"
        engine._set_mark(SLUG, "Up", D("0.55"))
        asyncio.run(ctl._auto_refresh_once())
        assert len(ctl.sent) == 2 and ctl.sent[-1][1] == 7 and "+$1.50" in ctl.sent[-1][0]

        cb["callback_query"]["data"] = "m"
        asyncio.run(ctl._dispatch(cb))
        assert ctl._auto is None, "leaving the screen stops the refresh"
        asyncio.run(ctl._auto_refresh_once())
        assert len(ctl.sent) == 3

        cb["callback_query"]["data"] = "lv:pos:0"
        assert ctl._auto_screen("lv:pos:0") and not ctl._auto_screen("pd:0")
        ctl._auto = {"data": "pos:0", "message_id": 7, "until": time.time() - 1, "body": "", "sent": 0}
        asyncio.run(ctl._auto_refresh_once())
        assert ctl._auto is None, "stops by itself after 10 minutes"
    finally:
        engine.ledger.close()


def _filled_engine(tmp_path, **kw):
    from bot.engine import Window
    from bot.execution import Fill

    engine = TradingEngine(BotConfig(db_path=str(tmp_path / "m.db"), strategy="maker_ladder", **kw))
    window = Window(slug=SLUG, asset="BTC", timeframe="5m", condition_id="c",
                    tokens={"Up": "tu", "Down": "td"}, start_ts=time.time() - 60, end_ts=time.time() + 240,
                    tick=D("0.01"), min_shares=D("5"), fee_rate=D("0"), fee_exponent=D("1"))
    engine.windows[SLUG] = window
    sent = []
    engine.set_notifier(sent.append)
    for outcome, shares, price in (("Up", "1.6", "0.52"), ("Up", "3.4", "0.52"), ("Up", "5", "0.51"),
                                   ("Down", "5", "0.44")):
        oid = engine.paper.place(outcome=outcome, token_id="t" + outcome[0].lower(), price=D(price),
                                 shares=D(shares), best_ask=D("0.99"), bid_size_at_price=D("0"))
        engine._apply_fill(window, Fill(order_id=oid, outcome=outcome, shares=D(shares), price=D(price),
                                        fee=D("0"), role="MAKER"))
    return engine, sent


def test_buys_are_reported_once_per_market_in_plain_words(tmp_path):
    engine, sent = _filled_engine(tmp_path)
    try:
        engine._flush_fill_notes()
        assert sent == [], "waits a few seconds to group the fills"
        engine._flush_fill_notes(force=True)
        assert len(sent) == 1
        text = sent[0]
        assert text.startswith("🛒 Купил · BTC рынок до ")
        assert "«Вверх» 5 шт по 52¢ = $2.60" in text, "split fills at one price are one line"
        assert "«Вверх» 5 шт по 51¢ = $2.55" in text and "«Вниз» 5 шт по 44¢ = $2.20" in text
        assert text.endswith("В рынке: Вверх 10 · Вниз 5 (пар 5)")
        engine._flush_fill_notes(force=True)
        assert len(sent) == 1, "nothing twice"
    finally:
        engine.ledger.close()


def test_buy_messages_can_be_switched_off(tmp_path):
    engine, sent = _filled_engine(tmp_path, notify_fills=False)
    try:
        engine._flush_fill_notes(force=True)
        assert sent == []
    finally:
        engine.ledger.close()


def test_buy_message_says_when_pairs_were_exchanged(tmp_path):
    """Local run 03.12: «bought Down 5 · В рынке: Вверх 0 · Вниз 0» — the pair
    had been exchanged for $1 and the message did not say so."""
    engine, sent = _filled_engine(tmp_path)
    try:
        assert asyncio.run(engine._merge(engine.windows[SLUG])) > 0
        engine._flush_fill_notes(force=True)
        text = sent[-1]
        assert "🔁 Обменял 5 пар «Вверх+Вниз» на $1: +$0.22" in text
        assert text.endswith("В рынке: Вверх 5 · Вниз 0")
    finally:
        engine.ledger.close()
