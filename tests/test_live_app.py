"""The live app: page at /, classic panel at /classic, /api/pulse read-only."""

from __future__ import annotations

import time
from decimal import Decimal as D

from fastapi.testclient import TestClient

from bot.config import BotConfig
from bot.engine import TradingEngine, Window
from bot.fair_value import SecondPrices
from bot.web import create_app


def _engine(tmp_path):
    return TradingEngine(BotConfig(db_path=str(tmp_path / "m.db"), strategy="maker_ladder", bankroll_usd=450,
                                   dashboard_pin="1234", audit_token="tok"))



def test_app_page_and_classic(tmp_path):
    engine = _engine(tmp_path)
    try:
        client = TestClient(create_app(engine))
        page = client.get("/").text
        assert "PolyBot Live" in page and "/api/pulse" in page and "/classic" in page
        assert "Введите PIN" in client.get("/classic").text
    finally:
        engine.ledger.close()


def test_pulse_needs_pin_and_shows_market(tmp_path):
    engine = _engine(tmp_path)
    try:
        now = time.time()
        prices = SecondPrices(keep_s=3600)
        for s in range(int(now) - 200, int(now) + 1):
            prices.add(s + 0.5, 45000.0 + (s % 7), now=s + 0.5)

        class Spot:
            pass
        spot = Spot()
        spot.prices = prices  # type: ignore[attr-defined]
        engine.spot = spot
        start = int(now) - 100
        window = Window(slug=f"btc-updown-5m-{start}", asset="BTC", timeframe="5m", condition_id="c",
                        tokens={"Up": "tu", "Down": "td"}, start_ts=start, end_ts=start + 300,
                        tick=D("0.01"), min_shares=D("5"), fee_rate=D("0"), fee_exponent=D("1"))
        window.plan = {"why": "нет перевеса по модели", "touch": {"Up": [0.5, 0.51]}}
        engine.windows[window.slug] = window
        engine._last_fair[window.slug] = 0.61
        client = TestClient(create_app(engine))
        assert client.get("/api/pulse").status_code == 401
        body = client.get("/api/pulse?series=60", headers={"X-Bot-Pin": "1234"}).json()
        assert body["spot"] and 50 <= len(body["series"]) <= 62
        w = body["windows"][0]
        assert w["slug"] == window.slug and w["fair_up"] == 0.61 and w["start_price"] > 45000
        assert w["plan"]["why"] and w["orders"] == []
        assert client.get("/api/pulse", headers={"Authorization": "Bearer tok"}).status_code == 200
        assert client.post("/api/action/pause", headers={"Authorization": "Bearer tok"}).status_code == 401
    finally:
        engine.ledger.close()
