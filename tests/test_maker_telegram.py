"""Telegram in the primary maker-strategy mode."""

from __future__ import annotations

import asyncio
from decimal import Decimal

from bot.config import BotConfig
from bot.engine import TradingEngine
from bot.telegram_ctl import TelegramController

KW = dict(condition_id="c", asset="BTC", timeframe="5m")
SLUG = "btc-updown-5m-1796074800"


def _callbacks(keyboard):
    return [b["callback_data"] for row in keyboard.get("inline_keyboard", []) for b in row]


def _engine(tmp_path):
    return TradingEngine(BotConfig(db_path=str(tmp_path / "polybot-maker.db"), strategy="maker_ladder",
                                   bankroll_usd=2500, enabled_timeframes=["5m", "15m"]))


def test_every_maker_button_routes_to_a_working_screen(tmp_path):
    engine = _engine(tmp_path)
    tg = TelegramController(engine)
    try:
        seen, queue = set(), ["m"]
        skip = ("ok:", "pause", "resume", "tf:")
        while queue:
            data = queue.pop()
            if data in seen:
                continue
            seen.add(data)
            text, keyboard = asyncio.run(tg.handle(data, callback=True))
            assert text and "Не удалось выполнить" not in text, data
            assert len(text) <= 4000
            queue += [c for c in _callbacks(keyboard) if not c.startswith(skip)]
        # "st" (old Results button) still answers, with the same Итоги screen.
        assert "Итоги" in asyncio.run(tg.handle("st", callback=True))[0]
        for required in ("pf", "bot", "pos:0", "h:all:d:0", "strat", "set", "hl", "help",
                         "hp:how", "hp:risk", "h:fill:d:0", "h:merge:d:0", "h:result:d:0"):
            assert required in seen
        assert not any(c.startswith(("w", "sm")) and c not in ("set",) for c in seen if c != "w"), seen
        text, _ = asyncio.run(tg.handle("m", callback=True))
        assert "PolyBot" in text and "учебные" in text
    finally:
        engine.ledger.close()


def test_history_shows_fills_merges_and_results(tmp_path):
    engine = _engine(tmp_path)
    tg = TelegramController(engine)
    try:
        engine.ledger.record_fill(mode="paper", slug=SLUG, outcome="Up", role="MAKER", shares="10",
                                  price="0.64", notional="6.4", fee="0", **KW)
        engine.ledger.record_merge(mode="paper", slug=SLUG, pairs="2.858570", pnl="0.171514")
        engine.ledger.record_resolution(mode="paper", slug=SLUG, winner="Up", pnl="1.2", payout="7.14", **KW)
        text, _ = asyncio.run(tg.handle("h:all:d:0", callback=True))
        assert "🛒" in text and "🔁" in text and "победил «Вверх»" in text
        text, _ = asyncio.run(tg.handle("h:merge:d:0", callback=True))
        assert "обменяли пары" in text and "🛒" not in text
    finally:
        engine.ledger.close()


def test_maker_settings_validate_confirm_and_timeframe_toggle(tmp_path):
    engine = _engine(tmp_path)
    tg = TelegramController(engine)
    try:
        asyncio.run(tg.handle("si:order_clip_usd", callback=True))
        text, keyboard = asyncio.run(tg.handle("5000"))
        assert "❌" in text
        text, keyboard = asyncio.run(tg.handle("20"))
        assert "$20" in text
        token = next(c for c in _callbacks(keyboard) if c.startswith("ok:"))
        asyncio.run(tg.handle(token, callback=True))
        assert engine.cfg.order_clip_usd == 20.0
        asyncio.run(tg.handle("tf:15m", callback=True))
        assert engine.cfg.enabled_timeframes == ["5m"]
        asyncio.run(tg.handle("tf:5m", callback=True))  # never empty
        assert engine.cfg.enabled_timeframes == ["5m"]
        # The price model covers BTC 5m only: other windows cannot be enabled.
        text, _ = asyncio.run(tg.handle("tf:1h", callback=True))
        assert "только на 5-минутных" in text
        assert engine.cfg.enabled_timeframes == ["5m"]
    finally:
        engine.ledger.close()


def test_maker_status_and_health_are_honest_when_idle(tmp_path):
    engine = _engine(tmp_path)
    tg = TelegramController(engine)
    try:
        engine.running = True
        engine.paused = False
        health = engine.health()
        assert health["status"] == "waiting", "no market in work yet must not say working"
        text, _ = asyncio.run(tg.handle("bot", callback=True))
        assert "Открытых рынков сейчас: 0" in text and "Что делает бот" in text
        engine.paused = True
        assert engine.health()["status"] == "paused"
    finally:
        engine.ledger.close()


def test_wallet_screens_are_explained_not_broken_in_maker_mode(tmp_path):
    engine = _engine(tmp_path)
    tg = TelegramController(engine)
    try:
        for old in ("w", "wallets", "mode_exact", "cmp"):
            text, _ = asyncio.run(tg.handle(old, callback=True))
            assert "Не удалось выполнить" not in text
        text, _ = asyncio.run(tg.handle("w", callback=True))
        assert "не копируется" in text
    finally:
        engine.ledger.close()
