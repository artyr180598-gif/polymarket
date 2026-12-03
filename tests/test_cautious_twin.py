"""Cautious twin account: same strategy, strictest paper fills, own database."""

from __future__ import annotations

import asyncio

from bot.config import BotConfig
from bot.engine import TradingEngine
from bot.telegram_ctl import TelegramController


def _cfg(tmp_path, **kw):
    return BotConfig(db_path=str(tmp_path / "main.db"), strategy="maker_ladder", bankroll_usd=2500,
                     maker_twin=True, telegram_bot_token="t", telegram_chat_id="1", **kw)


def test_cautious_config_only_changes_fill_rules_and_storage(tmp_path):
    cfg = _cfg(tmp_path)
    twin = cfg.cautious_config()
    assert twin.db_path.endswith("polybot-maker-cautious.db") and twin.db_path != cfg.db_path
    assert twin.maker_step_ahead is False and twin.maker_trade_through is False
    assert twin.telegram_bot_token == "" and twin.maker_twin is False
    for key in ("strategy", "bankroll_usd", "maker_min_edge", "max_window_risk_usd",
                "max_total_exposure_usd", "rung_shares", "enabled_timeframes", "maker_fair"):
        assert getattr(twin, key) == getattr(cfg, key), key
    assert _cfg(tmp_path, maker_twin_db_path=str(tmp_path / "x.db")).cautious_config().db_path.endswith("x.db")


def test_engines_use_separate_books_and_the_screen_shows_both(tmp_path):
    cfg = _cfg(tmp_path)
    main = TradingEngine(cfg)
    twin = TradingEngine(cfg.cautious_config())
    try:
        assert main.paper.trade_through is True and twin.paper.trade_through is False
        ctl = TelegramController(main, maker=twin)
        text, keyboard = asyncio.run(ctl.handle("cmp", callback=True))
        assert "Обычный счёт" in text and "Осторожный счёт" in text
        menu, menu_kb = asyncio.run(ctl.handle("menu", callback=True))
        assert "Обычный счёт" in menu and "Осторожный счёт" in menu
        labels = str(menu_kb)
        assert "💼 Обычный счёт" in labels and "🛡 Осторожный счёт" in labels, "both accounts one tap from the menu"
        summary, summary_kb = asyncio.run(ctl.handle("pf", callback=True))
        assert "Осторожный счёт" in summary and "cmp" in str(summary_kb) and "'tw'" in str(summary_kb)
        own, own_kb = asyncio.run(ctl.handle("tw", callback=True))
        assert own.startswith("<b>🛡 Осторожный счёт</b>") and "На счёте" in own
        assert "mk:" in str(own_kb) and "cmp" in str(own_kb)
        paused, paused_kb = asyncio.run(ctl.handle("mk:pause", callback=True))
        assert twin.paused and "mk:resume" in str(paused_kb) and "Осторожный счёт" in paused
    finally:
        main.ledger.close()
        twin.ledger.close()


def test_compare_api_returns_both_accounts(tmp_path):
    from fastapi.testclient import TestClient

    from bot.web import create_app

    cfg = _cfg(tmp_path, audit_token="tok")
    main = TradingEngine(cfg)
    twin = TradingEngine(cfg.cautious_config())
    try:
        client = TestClient(create_app(main, maker=twin))
        data = client.get("/api/compare", headers={"Authorization": "Bearer tok"}).json()
        assert set(data) >= {"main", "cautious", "cautious_audit"}
        assert data["cautious_audit"]["ok"]
    finally:
        main.ledger.close()
        twin.ledger.close()


def test_refresh_always_changes_the_message_and_confirms(tmp_path):
    cfg = _cfg(tmp_path)
    main = TradingEngine(cfg)
    try:
        ctl = TelegramController(main)
        posted, sent = [], []

        async def post(method, payload):
            posted.append((method, payload))
            return 200, "{}", {}

        async def send(text, keyboard=None, edit_id=None, html=True):
            sent.append((text, edit_id))

        ctl._session = object()
        ctl._post = post  # type: ignore[method-assign]
        ctl.send = send  # type: ignore[method-assign]
        update = {"callback_query": {"id": "q1", "data": "pf",
                                     "message": {"message_id": 7, "chat": {"id": 1}}}}
        asyncio.run(ctl._dispatch(update))
        assert sent and sent[0][1] == 7 and "🕒 обновлено" in sent[0][0]
        assert ("answerCallbackQuery", {"callback_query_id": "q1", "text": "Обновлено"}) in posted
    finally:
        main.ledger.close()
