"""BTC price model, spot feed parsing and fair-value quoting."""

from __future__ import annotations

import asyncio
import math
import random
from decimal import Decimal

from bot.fair_value import SecondPrices, _var_sum, fair_up, window_avg
from bot.spot_feed import SpotFeed
from bot.strategy import SideBook, plan_quotes

D = Decimal
START = 1_796_100_000
END = START + 300


def _flat(price=60000.0, start=START - 900, end=END, jitter=3.0, seed=1):
    rnd = random.Random(seed)
    prices = SecondPrices()
    p = price
    for sec in range(start, end):
        p += rnd.gauss(0, jitter)
        prices.add(sec, p, now=sec)
    return prices


def test_var_sum_matches_brute_force_random_walk_formula():
    for first, count in ((1, 1), (1, 5), (3, 4), (60, 60)):
        brute = sum(min(first + i, first + j) for i in range(count) for j in range(count))
        assert _var_sum(first, count) == brute


def test_settlement_average_uses_seconds_65_to_5_before_the_mark():
    prices = SecondPrices()
    for sec in range(START - 100, START + 10):
        prices.add(sec, 100.0 if START - 65 <= sec < START - 5 else 999.0, now=sec)
    assert window_avg(prices, START) == 100.0


def test_no_model_without_the_start_average():
    prices = SecondPrices()
    for sec in range(START + 10, START + 100):  # feed started after the window
        prices.add(sec, 60000.0, now=sec)
    assert fair_up(prices, START, END, START + 100) is None


def test_probability_tracks_the_move_and_converges_at_the_end():
    prices = _flat(jitter=2.0)
    start_avg = window_avg(prices, START)
    # Push the price $200 above the start average for the last two minutes.
    for sec in range(START + 180, END):
        prices.add(sec, start_avg + 200, now=sec)
    mid = fair_up(prices, START, END, START + 200)
    late = fair_up(prices, START, END, END - 2)
    assert mid is not None and late is not None
    assert mid.p_up > 0.9 and late.p_up > 0.999
    # A move down gives the mirror image.
    for sec in range(START + 180, END):
        prices.add(sec, start_avg - 200, now=sec)
    assert fair_up(prices, START, END, START + 200).p_up < 0.1


def test_even_window_is_near_half():
    prices = SecondPrices()
    rnd = random.Random(7)
    for sec in range(START - 900, START + 30):
        prices.add(sec, 60000.0 + rnd.choice((-1.0, 1.0)), now=sec)
    q = fair_up(prices, START, END, START + 30)
    assert q is not None and 0.3 < q.p_up < 0.7 and math.isfinite(q.sd)


def test_spot_feed_parses_binance_trades_and_klines():
    feed = SpotFeed()
    feed.apply({"e": "trade", "p": "60853.03", "T": 1_796_115_151_407}, now=1_796_115_151.5)
    feed.apply({"e": "trade", "p": "60860.00", "T": 1_796_115_151_900}, now=1_796_115_152.0)
    feed.apply({"e": "bogus"})
    feed.apply({"e": "trade", "p": "nan?", "T": 1})
    assert feed.prices.at(1_796_115_151) == 60860.0  # last print of the second
    assert feed.healthy(1_796_115_155) and not feed.healthy(1_796_115_170)
    added = feed.apply_klines([[1_796_115_100_000, "1", "1", "1", "60000.5", "0"],
                               ["bad"], [1_796_115_151_000, "1", "1", "1", "1.0", "0"]])
    assert added == 1, "a kline must not overwrite the live newest second"
    assert feed.prices.at(1_796_115_100) == 60000.5


def _sides(up_bid="0.60", up_ask="0.62", down_bid="0.37", down_ask="0.39"):
    return [SideBook("Up", D(up_bid), D(up_ask)), SideBook("Down", D(down_bid), D(down_ask))]


def _plan(fair, **kw):
    base = dict(tick=D("0.01"), min_shares=D("5"), share_step=D("0.01"), clip_usd=D("16"),
                window_spent=D("0"), window_cap=D("80"), side_spent={}, free_cash=D("2500"),
                total_exposure=D("0"), exposure_cap=D("640"), hedge_cap=D("1.00"))
    base.update(kw)
    return plan_quotes(_sides(), fair_up=None if fair is None else D(fair), **base)


def test_bids_stay_at_least_the_edge_under_the_model():
    quotes = _plan("0.70")  # Up worth 70¢, Down 30¢
    ups = [q for q in quotes if q.outcome == "Up"]
    assert ups and max(q.price for q in ups) <= D("0.67")
    assert ups[0].price == D("0.60"), "touch is already 10¢ under fair: quote at the touch"
    downs = [q for q in quotes if q.outcome == "Down"]
    # Down's touch (37¢) is above its 30¢ value: only bids at <= 27¢ may rest.
    assert all(q.price <= D("0.27") for q in downs)


def test_overpriced_side_is_not_bought_and_far_cap_is_skipped():
    assert _plan("0.50") == [] or all(q.price <= D("0.47") for q in _plan("0.50"))
    # Up touch 60¢, fair 45¢: cap 42¢ is 18¢ under the touch -> no Up ladder.
    assert not [q for q in _plan("0.45") if q.outcome == "Up"]


def test_underdog_can_open_when_the_model_says_it_is_cheap():
    quotes = _plan("0.45")  # Down worth 55¢, bid 37¢
    downs = [q for q in quotes if q.outcome == "Down"]
    assert downs and downs[0].price == D("0.37")


def test_hedge_is_capped_near_the_model():
    held = dict(held_shares={"Up": D("20")}, held_avg={"Up": D("0.60")})
    hedges = _plan("0.90", **held)  # Down worth 10¢: do not pay 37¢ for it
    assert not [q for q in hedges if q.outcome == "Down"]
    hedges = _plan("0.62", **held)  # Down worth 38¢: hedge up to 40¢ allowed
    assert [q for q in hedges if q.outcome == "Down"]


def _engine(tmp_path):
    from bot.engine import TradingEngine
    from tests.copy_harness import cfg

    return TradingEngine(cfg(db_path=str(tmp_path / "f.db"), strategy="maker_ladder", bankroll_usd=2500))


def _window(start):
    from bot.engine import Window

    return Window(slug=f"btc-updown-5m-{start}", asset="BTC", timeframe="5m", condition_id="c",
                  tokens={"Up": "tu", "Down": "td"}, start_ts=start, end_ts=start + 300,
                  tick=D("0.01"), min_shares=D("5"), fee_rate=D("0"), fee_exponent=D("1"))


def _drive(engine, window):
    async def book(token):
        if token == "tu":
            return [{"price": "0.60", "size": "100"}], [{"price": "0.62", "size": "100"}]
        return [{"price": "0.37", "size": "100"}], [{"price": "0.39", "size": "100"}]

    async def no_prints(_w):
        return []

    async def no_merge(_w):
        return D(0)

    engine._book = book  # type: ignore[method-assign]
    engine._paper_prints = no_prints  # type: ignore[method-assign]
    engine._merge = no_merge  # type: ignore[method-assign]
    engine.paused = False
    asyncio.run(engine._on_window(window))


def test_engine_opens_nothing_without_a_fresh_btc_price(tmp_path):
    import time

    engine = _engine(tmp_path)
    try:
        now = int(time.time())
        window = _window(now - 60)
        _drive(engine, window)
        assert engine.paper.orders == {}, "fail closed: no price model, no ladder"
        assert engine.health()  # health still renders
    finally:
        engine.ledger.close()


def test_engine_quotes_under_the_model_and_records_it_on_fills(tmp_path):
    import time

    from bot.execution import Fill

    engine = _engine(tmp_path)
    try:
        now = int(time.time())
        start = now - 60
        rnd = random.Random(3)
        for sec in range(start - 900, now + 1):
            engine.spot.prices.add(sec, 60000.0 + rnd.gauss(0, 1.0), now=sec)
        for sec in range(start + 1, now + 1):  # BTC well above the start: Up is likely
            engine.spot.prices.add(sec, 60150.0, now=sec)
        window = _window(start)
        _drive(engine, window)
        orders = list(engine.paper.orders.values())
        assert orders and all(o.outcome == "Up" for o in orders)
        p_up = engine._last_fair[window.slug]
        assert p_up > 0.9
        assert all(o.price <= D(str(p_up)) - D("0.03") for o in orders)
        order = orders[0]
        engine._apply_fill(window, Fill(order_id=order.order_id, outcome="Up", shares=D("5"),
                                        price=order.price, fee=D("0"), role="MAKER", trade_ts=now))
        row = engine.ledger.conn.execute("SELECT model_fair FROM fills").fetchone()
        assert row and float(row["model_fair"]) > 0.9
        assert engine.verify_accounting(full=True)["ok"]
        engine.running = True
        assert any(c["name"] == "spot" for c in engine.health()["components"])
        engine.running = False
    finally:
        engine.ledger.close()


def test_model_report_groups_settled_fills_by_edge(tmp_path):
    import asyncio as _a

    from bot.telegram_ctl import TelegramController

    engine = _engine(tmp_path)
    try:
        led = engine.ledger
        common = dict(mode="paper", condition_id="c", asset="BTC", timeframe="5m", role="MAKER",
                      fee="0", order_id="o")
        led.record_fill(slug="s1", outcome="Up", shares="10", price="0.60", notional="6", model_fair="0.70", **common)
        led.record_fill(slug="s1", outcome="Down", shares="10", price="0.40", notional="4", model_fair="0.38", **common)
        led.record_fill(slug="s2", outcome="Up", shares="10", price="0.50", notional="5", model_fair="", **common)
        led.record_resolution(mode="paper", slug="s1", condition_id="c", asset="BTC", timeframe="5m",
                              winner="Up", pnl="0", payout="10")
        report = {r["bucket"]: r for r in led.model_edge_report("paper")}
        assert report["8¢+ дешевле"]["fills"] == 1 and report["8¢+ дешевле"]["pnl"] == 4.0
        assert report["дороже оценки модели"]["fills"] == 1 and report["дороже оценки модели"]["pnl"] == -4.0
        assert sum(r["fills"] for r in report.values()) == 2, "unsettled and model-less fills are skipped"
        text, _ = _a.run(TelegramController(engine).handle("strat", callback=True))
        assert "Проверка оценки бота" in text and "8¢+ дешевле" in text
    finally:
        engine.ledger.close()


def test_fast_market_widens_the_margin():
    calm = _plan("0.70")
    fast = plan_quotes(_sides(), fair_up=D("0.70"), fair_move=D("0.05"), tick=D("0.01"), min_shares=D("5"),
                       share_step=D("0.01"), clip_usd=D("16"), window_spent=D("0"), window_cap=D("80"),
                       side_spent={}, free_cash=D("2500"), total_exposure=D("0"), exposure_cap=D("640"),
                       hedge_cap=D("1.00"))
    assert max(q.price for q in calm if q.outcome == "Up") == D("0.60")
    assert all(q.price <= D("0.62") for q in fast if q.outcome == "Up")  # 0.70 - 0.03 - 0.05
    assert all(q.price <= D("0.22") for q in fast if q.outcome == "Down")


def test_model_reports_how_fast_the_probability_moves():
    prices = _flat(jitter=3.0)
    q_early = fair_up(prices, START, END, START + 20)
    q_late = fair_up(prices, START, END, END - 20)
    assert q_early is not None and q_late is not None
    assert 0 < q_early.move < 0.5 and q_late.move >= 0


def test_spot_move_wakes_the_quoting_loop():
    feed = SpotFeed()
    event = feed.moved_event()
    feed.apply({"e": "trade", "p": "60000", "T": 1_000_000}, now=1_000.0)
    event.clear()
    feed.apply({"e": "trade", "p": "60001", "T": 1_000_100}, now=1_000.1)
    assert not event.is_set(), "$1 is noise"
    feed.apply({"e": "trade", "p": "60004", "T": 1_000_200}, now=1_000.2)
    assert event.is_set()


def test_print_below_our_bid_fills_us_first_when_trade_through_is_on():
    from bot.books import apply_trade_print

    kw = dict(queue_ahead=D("50"), remaining=D("10"), our_price=D("0.60"),
              trade_price=D("0.55"), trade_size=D("4"), taker_side="BUY")
    assert apply_trade_print(**kw) == (D("50"), D("0")), "old rule unchanged by default"
    assert apply_trade_print(**kw, trade_through=True) == (D("0"), D("4"))
    # A print above us, or a taker-side print, never fills a bid.
    assert apply_trade_print(**{**kw, "trade_price": D("0.65")}, trade_through=True)[1] == 0
    assert apply_trade_print(**{**kw, "taker_side": "SELL"}, trade_through=True)[1] == 0


def test_step_ahead_bids_one_tick_over_the_touch_only_inside_the_model():
    base = dict(tick=D("0.01"), min_shares=D("5"), share_step=D("0.01"), clip_usd=D("16"),
                window_spent=D("0"), window_cap=D("80"), side_spent={}, free_cash=D("2500"),
                total_exposure=D("0"), exposure_cap=D("640"), hedge_cap=D("1.00"))
    ahead = plan_quotes(_sides(), fair_up=D("0.70"), step_ahead=True, **base)
    assert max(q.price for q in ahead if q.outcome == "Up") == D("0.61")
    # Fair 0.62: cap 0.59 is under the touch, so no step ahead.
    capped = plan_quotes(_sides(), fair_up=D("0.62"), step_ahead=True, **base)
    assert max(q.price for q in capped if q.outcome == "Up") == D("0.59")
    # Never at or through the ask (post-only).
    tight = plan_quotes([SideBook("Up", D("0.60"), D("0.61")), SideBook("Down", D("0.37"), D("0.39"))],
                        fair_up=D("0.80"), step_ahead=True, **base)
    assert max(q.price for q in tight if q.outcome == "Up") == D("0.60")


def test_model_keeps_buying_the_held_side_while_it_is_cheap():
    base = dict(tick=D("0.01"), min_shares=D("5"), share_step=D("0.01"), clip_usd=D("48"),
                window_spent=D("100"), window_cap=D("600"), side_spent={"Up": D("70"), "Down": D("5")},
                free_cash=D("2000"), total_exposure=D("100"), exposure_cap=D("1800"), hedge_cap=D("1.00"),
                held_shares={"Up": D("100"), "Down": D("20")}, held_avg={"Up": D("0.70"), "Down": D("0.25")},
                rung_shares=D("30"))
    sides = [SideBook("Up", D("0.78"), D("0.80")), SideBook("Down", D("0.20"), D("0.22"))]
    quotes = plan_quotes(sides, fair_up=D("0.88"), step_ahead=True, **base)
    ups = [q for q in quotes if q.outcome == "Up"]
    assert ups and max(q.price for q in ups) == D("0.79"), "cheap held side is still bought"
    # Without the model the old balancing rule still applies.
    assert not [q for q in plan_quotes(sides, **base) if q.outcome == "Up"]


def test_quiet_seconds_carry_the_last_price_so_the_model_still_prices():
    prices = SecondPrices()
    # A trade only every 4 seconds: most seconds have no print.
    for sec in range(START - 900, START + 60, 4):
        prices.add(sec + 0.5, 60000.0 + (sec % 7), now=sec)
    assert prices.coverage(START - 65, START - 5) == 1.0
    assert fair_up(prices, START, END, START + 60) is not None


def _broker(latency=0.0):
    from bot.accounting import Portfolio
    from bot.execution import PaperBroker

    port = Portfolio(initial_cash=D("1000"), cash=D("1000"))
    return PaperBroker(port, trade_through=True, latency_s=latency)


def test_one_print_is_shared_by_our_bids_never_counted_twice():
    broker = _broker()
    for price in ("0.61", "0.60", "0.59", "0.58"):
        broker.place(outcome="Up", token_id="t", price=D(price), shares=D("30"),
                     best_ask=D("0.62"), bid_size_at_price=D("0"))
    for order in broker.orders.values():
        order.placed_at = 100.0
    fills = broker.on_trade("t", D("0.50"), D("45"), "BUY", trade_ts=105)
    assert sum(f.shares for f in fills) == D("45"), "a 45-share print fills 45 shares in total"
    assert [f.price for f in fills] == [D("0.61"), D("0.60")], "best price first"
    assert [f.shares for f in fills] == [D("30"), D("15")]


def test_order_latency_keeps_a_late_cancel_exposed():
    broker = _broker(latency=0.3)
    oid = broker.place(outcome="Up", token_id="t", price=D("0.60"), shares=D("10"),
                       best_ask=D("0.62"), bid_size_at_price=D("0"))
    broker.orders[oid].placed_at = 99.9
    assert broker.on_trade("t", D("0.55"), D("5"), "BUY", trade_ts=100) == [], "not resting yet"
    broker.cancel(oid)
    broker.ghosts[oid].cancel_ts = 104.8
    fills = broker.on_trade("t", D("0.55"), D("5"), "BUY", trade_ts=105)
    assert fills and fills[0].shares == D("5"), "cancel at 104.8 reaches the book after 105"


def test_size_that_appears_at_our_price_right_after_placement_is_ahead_of_us():
    broker = _broker()
    oid = broker.place(outcome="Up", token_id="t", price=D("0.61"), shares=D("30"),
                       best_ask=D("0.62"), bid_size_at_price=D("0"))
    broker.orders[oid].placed_at = 100.0
    broker.observe_level(oid, D("50"), now=100.6, grace_s=1.0)   # a faster bot joined
    broker.observe_level(oid, D("500"), now=102.0, grace_s=1.0)  # later arrivals are behind us
    assert broker.orders[oid].queue_ahead == D("50")
    assert broker.on_trade("t", D("0.61"), D("40"), "BUY", trade_ts=101) == []
    fills = broker.on_trade("t", D("0.61"), D("40"), "BUY", trade_ts=102)
    assert fills[0].shares == D("30") and fills[0].book == "level"
    oid2 = broker.place(outcome="Up", token_id="t", price=D("0.70"), shares=D("10"),
                        best_ask=D("0.72"), bid_size_at_price=D("0"))
    broker.orders[oid2].placed_at = 100.0
    assert broker.on_trade("t", D("0.65"), D("5"), "BUY", trade_ts=103)[0].book == "through"


def test_position_result_text_never_hides_the_number():
    from bot.tg_views import _pnl_text

    assert _pnl_text({"unrealized": "5", "estimate": "5", "ended": False}) == "+$5.00"
    stale = _pnl_text({"unrealized": None, "estimate": "-2.5", "ended": False})
    assert "−$2.50" in stale or "-$2.50" in stale
    closed = _pnl_text({"unrealized": None, "estimate": "12", "ended": True})
    assert "ждём официальный итог" in closed and "+$12.00" in closed


def test_cancelled_orders_count_against_the_market_cap(tmp_path):
    import time as _t

    engine = _engine(tmp_path)
    try:
        engine.cfg.max_window_risk_usd = 45.0
        now = int(_t.time())
        start = now - 60
        rnd = random.Random(3)
        for sec in range(start - 900, now + 1):
            engine.spot.prices.add(sec, 60000.0 + rnd.gauss(0, 1.0), now=sec)
        for sec in range(start + 1, now + 1):
            engine.spot.prices.add(sec, 60150.0, now=sec)
        window = _window(start)
        oid = engine.paper.place(outcome="Up", token_id="tu", price=D("0.60"), shares=D("80"),
                                 best_ask=D("0.62"), bid_size_at_price=D("0"))
        engine.paper.cancel(oid)  # ghost: $48 may still fill
        _drive(engine, window)
        assert window.plan["spent"] >= 48 and window.plan["quotes"] == 0
        assert window.plan["why"].startswith("лимит на рынок") and window.plan["ghost"] >= 48
    finally:
        engine.ledger.close()


def test_side_without_any_bid_is_marked_zero_not_left_stale(tmp_path):
    engine = _engine(tmp_path)
    try:
        import time as _t
        window = _window(int(_t.time()) - 200)

        async def book(token):
            if token == "tu":
                return [], [{"price": "0.01", "size": "500"}]   # nobody buys Up
            return [{"price": "0.99", "size": "500"}], []

        async def nothing(_w):
            return []

        async def no_merge(_w):
            return D(0)

        engine._book = book  # type: ignore[method-assign]
        engine._paper_prints = nothing  # type: ignore[method-assign]
        engine._merge = no_merge  # type: ignore[method-assign]
        engine.marks[(window.slug, "Up")] = D("0.30")
        engine.mark_updated_at[(window.slug, "Up")] = engine._clock() - 100
        asyncio.run(engine._on_window(window))
        assert engine.marks[(window.slug, "Up")] == 0
        assert engine._clock() - engine.mark_updated_at[(window.slug, "Up")] < 5
        assert engine.marks[(window.slug, "Down")] == D("0.99")
    finally:
        engine.ledger.close()


def test_model_prices_only_btc_five_minute_windows(tmp_path):
    from bot.engine import Window
    from bot.fair_value import model_supports

    assert model_supports("BTC", "5m") and model_supports("btc", "5M")
    assert not model_supports("BTC", "15m") and not model_supports("ETH", "5m")
    engine = _engine(tmp_path)
    try:
        import time as _t
        now = int(_t.time())
        for sec in range(now - 1200, now + 1):
            engine.spot.prices.add(sec, 60000.0 + (sec % 5), now=sec)
        for asset, tf, dur in (("BTC", "5m", 300), ("BTC", "15m", 900), ("BTC", "1h", 3600), ("ETH", "5m", 300)):
            w = Window(slug=f"{asset.lower()}-updown-{tf}-{now - 60}", asset=asset, timeframe=tf, condition_id="c",
                       tokens={"Up": "a", "Down": "b"}, start_ts=now - 60, end_ts=now - 60 + dur,
                       tick=D("0.01"), min_shares=D("5"), fee_rate=D("0"), fee_exponent=D("1"))
            assert (engine._fair(w) is not None) == (asset == "BTC" and tf == "5m"), (asset, tf)
    finally:
        engine.ledger.close()


def test_telegram_refuses_other_timeframes_in_maker_mode(tmp_path):
    from bot.telegram_ctl import TelegramController

    engine = _engine(tmp_path)
    try:
        engine.cfg.enabled_timeframes = ["5m"]
        ctl = TelegramController(engine)
        text, keyboard = asyncio.run(ctl.handle("tf:1h", callback=True))
        assert "только на 5-минутных" in text
        assert engine.cfg.enabled_timeframes == ["5m"]
        assert "tf:1h" not in str(keyboard) and "tf:5m" in str(keyboard)
    finally:
        engine.ledger.close()


def test_maker_watches_only_model_windows_by_default(monkeypatch, tmp_path):
    import os

    from bot.config import BotConfig

    monkeypatch.delenv("ENABLED_TIMEFRAMES", raising=False)
    monkeypatch.delenv("MAKER_FAIR", raising=False)
    monkeypatch.setenv("STRATEGY", "maker_ladder")
    monkeypatch.chdir(tmp_path)
    assert BotConfig.from_env(env_file=os.devnull).enabled_timeframes == ["5m"]
    monkeypatch.setenv("ENABLED_TIMEFRAMES", "5m,15m")
    assert BotConfig.from_env(env_file=os.devnull).enabled_timeframes == ["5m", "15m"]
