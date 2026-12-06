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


def test_app_data_folds_every_fill_per_market(tmp_path):
    """/api/app is not cut by the 40-fill limit of /api/state and sums each side exactly."""
    engine = _engine(tmp_path)
    led = engine.ledger
    try:
        base = dict(mode="paper", condition_id="c", asset="BTC", timeframe="5m", role="MAKER", fee="0")
        now = time.time()
        for i in range(60):   # 60 fills in one market: more than the state limit
            led.record_fill(slug="btc-updown-5m-100", outcome="Up", shares="5", price="0.70", notional="3.5",
                            ts=now - 600 + i, **base)
        for i in range(3):
            led.record_fill(slug="btc-updown-5m-100", outcome="Down", shares="5", price="0.20", notional="1.0",
                            ts=now - 500 + i, **base)
        led.record_merge(mode="paper", slug="btc-updown-5m-100", pairs="15", pnl="1.5")
        led.record_resolution(mode="paper", slug="btc-updown-5m-100", condition_id="c", asset="BTC",
                              timeframe="5m", winner="Up", payout="285", pnl="73.5")
        led.record_fill(slug="btc-updown-5m-400", outcome="Down", shares="10", price="0.66", notional="6.6",
                        ts=now - 5, **base)
        for k in range(900):
            led.record_equity(mode="paper", equity=str(450 + k / 100), cash="450", realized="0")
        client = TestClient(create_app(engine))
        assert client.get("/api/app").status_code == 401
        body = client.get("/api/app", headers={"Authorization": "Bearer tok"}).json()
        m = {x["slug"]: x for x in body["markets"]}
        closed = m["btc-updown-5m-100"]
        assert closed["fills"] == 63
        assert D(closed["sides"]["Up"]["shares"]) == 300 and D(closed["sides"]["Up"]["cost"]) == D("210")
        assert D(closed["sides"]["Up"]["avg"]) == D("0.7")
        assert D(closed["sides"]["Down"]["shares"]) == 15 and D(closed["cost"]) == D("213")
        assert D(closed["merged"]) == 15 and D(closed["merge_pnl"]) == D("1.5")
        assert closed["winner"] == "Up" and D(closed["pnl"]) == D("73.5")
        open_m = m["btc-updown-5m-400"]
        assert open_m["pnl"] is None and D(open_m["sides"]["Down"]["shares"]) == 10
        assert body["markets"][0]["slug"] == "btc-updown-5m-400"          # newest first
        eq = body["equity"]                                                # whole history, thinned
        assert body["equity_total_points"] == 900 and 300 <= len(eq) <= 451
        assert D(eq[0]["equity"]) == D("450") and D(eq[-1]["equity"]) == D("458.99")
        assert len(body["fills"]) == 64 and body["fills"][-1]["slug"] == "btc-updown-5m-400"
    finally:
        engine.ledger.close()


def test_app_never_reads_missing_balance_as_zero():
    """Right after a market ends its book is gone and /api/state sends equity=None.
    The page must estimate (cash + positions) instead of showing -$450."""
    from pathlib import Path
    page = (Path(__file__).parent.parent / "bot" / "static" / "app.html").read_text(encoding="utf-8")
    assert "function balance(s)" in page and "рынок закрылся, ждём итог" in page
    assert "Number(s.equity)" not in page          # the old code turned null into $0


def test_app_page_has_unique_element_ids():
    """Two elements with one id made the outcome boxes write into a chart."""
    import re
    from collections import Counter
    from pathlib import Path
    page = (Path(__file__).parent.parent / "bot" / "static" / "app.html").read_text(encoding="utf-8")
    html = page.split("<script>\n(() => {")[0]
    dup = [k for k, n in Counter(re.findall(r'\bid="([^"]+)"', html)).items() if n > 1]
    assert dup == []


def test_app_has_result_scene_life_steps_and_nav():
    from pathlib import Path
    page = (Path(__file__).parent.parent / "bot" / "static" / "app.html").read_text(encoding="utf-8")
    for needle in ('id="fxWrap"', "function renderLife()", 'id="nav"', 'id="steps"', "ПОБЕДА", "РЫНОК В МИНУС"):
        assert needle in page


def test_app_explains_itself_to_a_beginner():
    """Guide with live steps, decision gauge, calculator, glossary and tour are on the page."""
    from pathlib import Path
    page = (Path(__file__).parent.parent / "bot" / "static" / "app.html").read_text(encoding="utf-8")
    for needle in ('id="secHow"', 'id="gauge"', 'id="coreVerdict"', 'id="calc"', 'id="gloss"', 'id="tour"',
                   "function renderGauge()", "function renderHow()", "function edgeStats()", "const GLOSS", "polybot-tour-v1"):
        assert needle in page, needle
    # every "?" mark points at a glossary entry that exists
    import re
    gloss = set(re.findall(r"^\s+(\w+): \[\"", page.split("const GLOSS = {", 1)[1].split("};", 1)[0], re.M))
    for key in re.findall(r'class="gq" data-g="(\w+)"', page):
        assert key in gloss, key



def test_app_is_minimal_and_fits_phones():
    """Busy widgets are gone; the closed glossary cannot widen the page on phones."""
    import re
    from pathlib import Path
    page = (Path(__file__).parent.parent / "bot" / "static" / "app.html").read_text(encoding="utf-8")
    for gone in ('id="streams"', 'id="radial"', 'id="candles"', 'id="tape"', 'id="near"', 'id="feedBtc"', 'class="corner'):
        assert gone not in page, gone
    for kept in ('id="secNow"', 'id="nowCard"', 'id="lastRes"', 'id="secPrice"', 'id="secResults"', 'id="secMarkets"', 'id="mkMore"'):
        assert kept in page, kept
    gloss = re.search(r"#gloss\{[^}]*\}", page).group(0)
    assert "display:none" in gloss and "translateX" not in gloss
    # the live-money warning is the part of the status that phones keep
    assert '"РЕАЛЬНЫЙ счёт · торгует"' in page
