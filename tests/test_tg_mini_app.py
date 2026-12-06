"""Telegram Mini App: the owner opens the live app from the bot, no PIN."""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from urllib.parse import urlencode

from fastapi.testclient import TestClient

from bot.config import BotConfig
from bot.engine import TradingEngine
from bot.telegram_ctl import TelegramController
from bot.tg_webapp import app_url, init_user_id, owner_ok
from bot.web import create_app

TOKEN = "123456:ABCdefGHIjklMNOpqrSTUvwxYZ0123456789"
OWNER = 5306849919


def _init(user_id: int, token: str = TOKEN, age: float = 0.0, tamper: bool = False) -> str:
    fields = {"auth_date": str(int(time.time() - age)), "query_id": "AAH",
              "user": json.dumps({"id": user_id, "first_name": "A"}, separators=(",", ":"))}
    check = "\n".join(f"{k}={fields[k]}" for k in sorted(fields))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    fields["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    if tamper:
        fields["user"] = fields["user"].replace(str(user_id), str(user_id + 1))
    return urlencode(fields)


def test_signature_owner_age_and_tamper():
    assert init_user_id(_init(OWNER), TOKEN) == OWNER
    assert owner_ok(_init(OWNER), TOKEN, str(OWNER))
    assert not owner_ok(_init(OWNER + 7), TOKEN, str(OWNER))          # someone else
    assert not owner_ok(_init(OWNER, token="999:other"), TOKEN, str(OWNER))  # another bot
    assert not owner_ok(_init(OWNER, age=2 * 86400), TOKEN, str(OWNER))      # stale
    assert not owner_ok(_init(OWNER, tamper=True), TOKEN, str(OWNER))
    assert not owner_ok("", TOKEN, str(OWNER)) and not owner_ok("garbage", TOKEN, str(OWNER))


def test_app_url_needs_https():
    assert app_url("", "polymarket-production-d033b1ad.up.railway.app") == \
        "https://polymarket-production-d033b1ad.up.railway.app/"
    assert app_url("https://x.example/", "") == "https://x.example/"
    assert app_url("http://x.example", "") == "" and app_url("", "") == ""


def _engine(tmp_path, **over):
    cfg = BotConfig(db_path=str(tmp_path / "m.db"), strategy="maker_ladder", bankroll_usd=450,
                    dashboard_pin="1234", telegram_bot_token=TOKEN, telegram_chat_id=str(OWNER), **over)
    return TradingEngine(cfg)


def test_mini_app_reads_but_never_acts(tmp_path):
    engine = _engine(tmp_path)
    try:
        client = TestClient(create_app(engine))
        good = {"X-Tg-Init": _init(OWNER)}
        for path in ("/api/pulse", "/api/state", "/api/compare"):
            assert client.get(path, headers=good).status_code == 200, path
        assert client.get("/api/state", headers={"X-Tg-Init": _init(OWNER + 1)}).status_code == 401
        assert client.post("/api/action/pause", headers=good).status_code == 401
    finally:
        engine.ledger.close()


def test_menu_has_app_button_only_with_https_address(tmp_path, monkeypatch):
    engine = _engine(tmp_path, public_url="https://bot.example")
    try:
        _, kb = TelegramController(engine)._main()
        first = kb["inline_keyboard"][0][0]
        assert first["web_app"]["url"] == "https://bot.example/" and "приложение" in first["text"]
        engine.cfg.public_url = ""
        _, kb = TelegramController(engine)._main()
        assert not any("web_app" in b for r in kb["inline_keyboard"] for b in r)
    finally:
        engine.ledger.close()
    monkeypatch.setenv("RAILWAY_PUBLIC_DOMAIN", "x.up.railway.app")
    monkeypatch.delenv("PUBLIC_URL", raising=False)
    assert BotConfig.from_env().public_url == "https://x.up.railway.app"
