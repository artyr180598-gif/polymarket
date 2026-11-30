"""AUDIT_TOKEN is read-only: GET endpoints only, never actions."""

from __future__ import annotations

from fastapi.testclient import TestClient

from bot.config import BotConfig
from bot.engine import TradingEngine
from bot.web import create_app


def _client(tmp_path):
    engine = TradingEngine(BotConfig(db_path=str(tmp_path / "polybot-maker.db"), strategy="maker_ladder",
                                     bankroll_usd=2500, dashboard_pin="1234", audit_token="tok-abc"))
    return engine, TestClient(create_app(engine))


def test_token_reads_but_never_acts(tmp_path):
    engine, client = _client(tmp_path)
    engine._persist()
    try:
        auth = {"Authorization": "Bearer tok-abc"}
        for path in ("/api/statistics", "/api/health/details", "/api/audit/ledger", "/api/activity", "/api/state"):
            assert client.get(path, headers=auth).status_code == 200, path
        assert client.get("/api/audit/ledger", headers=auth).json()["ok"] is True
        for path in ("/api/action/pause", "/api/action/resume", "/api/action/kill"):
            assert client.post(path, headers=auth).status_code == 401, path
        assert client.get("/api/statistics", headers={"Authorization": "Bearer wrong"}).status_code == 401
        assert client.get("/api/statistics").status_code == 401
        assert client.get("/api/statistics", headers={"X-Bot-Pin": "1234"}).status_code == 200
        assert client.post("/api/action/pause", headers={"X-Bot-Pin": "1234"}).status_code == 200
    finally:
        engine.ledger.close()


def test_empty_token_grants_nothing(tmp_path):
    engine = TradingEngine(BotConfig(db_path=str(tmp_path / "m.db"), strategy="maker_ladder",
                                     dashboard_pin="1234", audit_token=""))
    client = TestClient(create_app(engine))
    try:
        assert client.get("/api/statistics", headers={"Authorization": "Bearer "}).status_code == 401
    finally:
        engine.ledger.close()
