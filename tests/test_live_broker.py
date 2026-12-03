"""Real-money broker and engine against a fake Polymarket exchange.

The fake mirrors the SDK calls the broker uses (place_limit_order,
cancel_order, cancel_all, list_open_orders().iter_items(), get_order,
send_order_heartbeat, merge_positions/redeem_positions().wait(),
get_balance_allowance). Every test checks the money identity too.
"""

from __future__ import annotations

import asyncio
from decimal import Decimal
from types import SimpleNamespace

from bot.accounting import Portfolio
from bot.config import BotConfig
from bot.engine import TradingEngine, Window
from bot.live_broker import LiveBroker

D = Decimal
SECRET = "0x" + "cd" * 32


class _Handle:
    def __init__(self, log, call):
        self.log, self.call = log, call

    async def wait(self):
        self.log.append(self.call)
        return SimpleNamespace(transaction_hash="0xh", transaction_id="t")


class FakeExchange:
    def __init__(self, balance_usd="100"):
        self.orders: dict[str, dict] = {}
        self.calls: list[tuple] = []
        self.reject_next = False
        self.raise_next = False
        self.balance = int(D(balance_usd) * 10**6)
        self.hb = ""
        self.mismatch_once = False
        self.tx: list[tuple] = []
        self.n = 0

    async def place_limit_order(self, *, token_id, price, size, side, post_only):
        self.calls.append(("place", token_id, price, size, side, post_only))
        if self.raise_next:
            self.raise_next = False
            raise RuntimeError("network")
        if self.reject_next:
            self.reject_next = False
            return SimpleNamespace(ok=False, code="INVALID", message="post only would cross")
        self.n += 1
        oid = f"X{self.n}"
        self.orders[oid] = {"id": oid, "size_matched": D(0), "original_size": D(size), "status": "LIVE"}
        return SimpleNamespace(ok=True, order_id=oid, status="live")

    async def cancel_order(self, *, order_id):
        self.calls.append(("cancel", order_id))
        if order_id in self.orders and self.orders[order_id]["status"] == "LIVE":
            self.orders[order_id]["status"] = "CANCELED"

    async def cancel_all(self):
        self.calls.append(("cancel_all",))
        for row in self.orders.values():
            if row["status"] == "LIVE":
                row["status"] = "CANCELED"

    def list_open_orders(self):
        rows = [SimpleNamespace(**r) for r in self.orders.values() if r["status"] == "LIVE"]

        class _P:
            async def iter_items(self_inner):
                for row in rows:
                    yield row
        return _P()

    async def get_order(self, *, order_id):
        return SimpleNamespace(**self.orders[order_id])

    def fill(self, oid, shares):
        row = self.orders[oid]
        row["size_matched"] += D(shares)
        if row["size_matched"] >= row["original_size"]:
            row["status"] = "MATCHED"

    async def send_order_heartbeat(self, *, heartbeat_id=""):
        if self.mismatch_once:
            self.mismatch_once = False
            err = type("OrderHeartbeatMismatchError", (Exception,), {})("stale")
            err.heartbeat_id = "srv-1"
            raise err
        self.calls.append(("hb", heartbeat_id))
        self.hb = "next-" + str(len(self.calls))
        return SimpleNamespace(heartbeat_id=self.hb)

    async def merge_positions(self, *, condition_id, amount):
        return _Handle(self.tx, ("merge", condition_id, amount))

    async def redeem_positions(self, *, condition_id):
        return _Handle(self.tx, ("redeem", condition_id))

    approved = True
    closed_only = False

    async def get_closed_only_mode(self):
        return self.closed_only

    async def get_trading_approvals_state(self):
        return SimpleNamespace(is_fully_approved=self.approved)

    async def setup_trading_approvals(self):
        self.calls.append(("approve",))
        self.approved = True
        return _Handle(self.tx, ("approve",))

    async def get_balance_allowance(self, *, asset_type):
        return SimpleNamespace(balance=self.balance, allowances={})


def _broker(balance="100"):
    port = Portfolio(initial_cash=D(balance), cash=D(balance))
    ex = FakeExchange(balance)
    return LiveBroker(port, client=ex), ex, port


def _place(broker, price="0.60", shares="10", token="tok"):
    return broker.place(outcome="Up", token_id=token, price=D(price), shares=D(shares),
                        best_ask=D("0.62"), bid_size_at_price=D("0"))


def _book(port, broker, fills):
    for f in fills:
        port.buy_fill(slug="s", condition_id="c", asset="BTC", timeframe="5m", outcome=f.outcome,
                      shares=f.shares, price=f.price, fee=f.fee, order_id=f.order_id)
        if f.order_id not in broker.orders and f.order_id not in broker.ghosts:
            port.unlock(f.order_id)
    broker.release_after_fills()
    assert port.check_invariants() == []


def test_post_only_buy_is_submitted_and_collateral_locked():
    broker, ex, port = _broker()
    oid = _place(broker)
    assert port.reserved == D("6.0") and port.cash == D("94")
    asyncio.run(broker.process_actions())
    assert ex.calls[0] == ("place", "tok", "0.60", "10.00", "BUY", True)
    assert broker.state[oid].exchange_id == "X1"
    assert _place(broker, price="0.62") is None, "never at or through the ask"


def test_rejected_order_releases_the_lock():
    broker, ex, port = _broker()
    ex.reject_next = True
    oid = _place(broker)
    asyncio.run(broker.process_actions())
    assert oid not in broker.orders and port.reserved == 0 and port.cash == D("100")
    assert broker.rejected_count == 1 and "отклонена" in broker.errors[-1]


def test_lost_response_never_resends_and_unknown_order_is_cancelled():
    broker, ex, port = _broker()
    ex.raise_next = True
    _place(broker)
    asyncio.run(broker.process_actions())
    assert port.reserved == 0, "unknown outcome: dropped locally, not re-sent"
    # It did reach the book on the exchange side:
    ex.orders["Z9"] = {"id": "Z9", "size_matched": D(0), "original_size": D(10), "status": "LIVE"}
    asyncio.run(broker.poll())
    assert ("cancel", "Z9") in ex.calls and broker.unknown_cancelled == 1


def test_partial_then_full_fill_from_the_exchange():
    broker, ex, port = _broker()
    oid = _place(broker)
    asyncio.run(broker.process_actions())
    ex.fill("X1", "4")
    asyncio.run(broker.poll())
    fills = broker.drain_fills({"tok"})
    assert [(f.shares, f.price, f.book) for f in fills] == [(D("4"), D("0.60"), "exchange")]
    _book(port, broker, fills)
    ex.fill("X1", "6")
    asyncio.run(broker.poll())
    fills = broker.drain_fills({"tok"})
    assert sum(f.shares for f in fills) == D("6") and oid not in broker.orders
    _book(port, broker, fills)
    assert port.reserved == 0 and port.cash == D("94")
    assert broker.drain_fills() == [], "no double fill on the next poll"
    asyncio.run(broker.poll())
    assert broker.drain_fills() == []


def test_cancel_after_partial_fill_books_the_fill_then_frees_the_rest():
    broker, ex, port = _broker()
    oid = _place(broker)
    asyncio.run(broker.process_actions())
    ex.fill("X1", "3")
    broker.cancel(oid)
    assert oid in broker.ghosts
    asyncio.run(broker.process_actions())  # sends the cancel and reads the final state
    assert ("cancel", "X1") in ex.calls
    fills = broker.drain_fills()
    assert sum(f.shares for f in fills) == D("3")
    _book(port, broker, fills)
    assert oid not in broker.ghosts and port.reserved == 0
    assert port.cash == D("100") - D("1.80")


def test_cancel_before_submit_sends_nothing():
    broker, ex, port = _broker()
    oid = _place(broker)
    broker.cancel(oid)
    asyncio.run(broker.process_actions())
    assert not [c for c in ex.calls if c[0] == "place"] and port.reserved == 0


def test_heartbeat_keeps_its_id_and_recovers_from_a_stale_one():
    broker, ex, _ = _broker()
    asyncio.run(broker.heartbeat())
    first = broker._heartbeat_id
    asyncio.run(broker.heartbeat())
    assert ex.calls[-1] == ("hb", first)
    ex.mismatch_once = True
    asyncio.run(broker.heartbeat())
    assert ex.calls[-1] == ("hb", "srv-1") and broker.last_heartbeat_ok > 0


def test_merge_uses_six_decimal_units_and_redeem_waits():
    broker, ex, _ = _broker()
    assert asyncio.run(broker.merge("0xc", D("12.3456789"))) is True
    assert ex.tx[-1] == ("merge", "0xc", 12345678)
    assert asyncio.run(broker.redeem("0xc")) is True and ex.tx[-1] == ("redeem", "0xc")
    assert asyncio.run(broker.collateral_balance()) == D("100")


def test_emergency_stop_cancels_everything_on_the_exchange():
    broker, ex, port = _broker()
    for price in ("0.58", "0.59", "0.60"):
        _place(broker, price=price)
    asyncio.run(broker.process_actions())
    asyncio.run(broker.cancel_everything())
    assert ("cancel_all",) in ex.calls and not broker.orders and port.reserved == 0


# ---- engine in live mode ----------------------------------------------------

def _engine(tmp_path, balance="100"):
    cfg = BotConfig(db_path=str(tmp_path / "main.db"), strategy="maker_ladder", live_enabled=True,
                    polymarket_deposit_wallet="0xW", polymarket_private_key=SECRET,
                    polymarket_relayer_api_key="relayer-secret", polymarket_relayer_address="0xR",
                    ).live_config()
    engine = TradingEngine(cfg)
    ex = FakeExchange(balance)

    async def factory(**kwargs):
        assert kwargs == {"private_key": SECRET, "deposit_wallet": "0xW",
                          "relayer_api_key": "relayer-secret", "relayer_address": "0xR", "rpc_url": None}
        return ex
    engine._live_client_factory = factory
    engine.paper.client = ex
    # As on connect: the bot's money is what the exchange holds.
    engine._live_sync_capital(D(balance))
    engine._live_resize()
    engine._live_offset = None
    engine._tasks = []
    engine.running = True
    return engine, ex


def _stop(engine):
    for task in engine._tasks:
        task.cancel()
    engine.running = False
    engine.ledger.close()


def test_engine_connects_stopped_and_switches_on_only_by_hand(tmp_path):
    engine, ex = _engine(tmp_path)

    async def go():
        await engine._live_start()
        assert ("cancel_all",) in ex.calls, "clean slate on start"
        assert engine.paused and engine._live_error == ""
        engine.resume()
        assert not engine.paused
        view = engine.live_view()
        assert view["trading"] and view["balance"] == "100"
        engine.pause()
        await asyncio.sleep(0)
    try:
        asyncio.run(go())
    finally:
        _stop(engine)


def test_underfunded_wallet_cannot_be_switched_on(tmp_path):
    engine, ex = _engine(tmp_path, balance="10")
    try:
        asyncio.run(engine._live_start())
        assert "пополните" in engine._live_error
        engine.resume()
        assert engine.paused
    finally:
        _stop(engine)


def test_balance_drift_stops_trading(tmp_path):
    engine, ex = _engine(tmp_path, balance="120")

    async def go():
        await engine._live_start()
        engine.resume()
        ex.balance -= 5 * 10**6  # money left the wallet without the bot knowing
        for _ in range(3):
            await engine._live_reconcile()
        assert engine.paused and "расходится" in engine._live_error
    try:
        asyncio.run(go())
    finally:
        _stop(engine)


def _window():
    import time as _t
    start = int(_t.time()) - 600
    return Window(slug=f"btc-updown-5m-{start}", asset="BTC", timeframe="5m", condition_id="0xc",
                  tokens={"Up": "tu", "Down": "td"}, start_ts=start, end_ts=start + 300,
                  tick=D("0.01"), min_shares=D("5"), fee_rate=D("0"), fee_exponent=D("1"))


def test_merge_is_booked_only_after_the_exchange_confirms(tmp_path):
    engine, ex = _engine(tmp_path)
    window = _window()
    port = engine.portfolio
    kw = dict(condition_id="0xc", asset="BTC", timeframe="5m")
    port.buy_fill(slug=window.slug, outcome="Up", shares=D("10"), price=D("0.40"), fee=D("0"), **kw)
    port.buy_fill(slug=window.slug, outcome="Down", shares=D("10"), price=D("0.50"), fee=D("0"), **kw)

    async def go():
        assert await engine._merge(window) == 0, "first pass only starts the on-chain merge"
        assert port.markets[window.slug].outcomes["Up"].shares == D("10")
        await window.live_merge_task
        assert ex.tx[-1] == ("merge", "0xc", 10_000_000)
        pnl = await engine._merge(window)
        assert pnl == D("1.0") and port.markets[window.slug].outcomes["Up"].shares == 0
        assert port.check_invariants() == []
    try:
        asyncio.run(go())
    finally:
        _stop(engine)


def test_payout_is_collected_on_chain_before_it_is_booked(tmp_path):
    engine, ex = _engine(tmp_path)
    window = _window()
    port = engine.portfolio
    port.buy_fill(slug=window.slug, outcome="Up", shares=D("10"), price=D("0.40"), fee=D("0"),
                  condition_id="0xc", asset="BTC", timeframe="5m")
    engine._session = object()

    async def winner(_w):
        return "Up"

    async def merge(_w):
        return D(0)
    engine._official_winner = winner
    engine._merge = merge

    async def go():
        await engine._resolve(window)
        assert not window.resolved and port.cash == D("96"), "not booked before the chain confirms"
        await window.live_redeem_task
        assert ex.tx[-1] == ("redeem", "0xc")
        await engine._resolve(window)
        assert window.resolved and port.cash == D("106") and port.realized == D("6")
    try:
        asyncio.run(go())
    finally:
        _stop(engine)


def test_exchange_fills_reach_the_books_through_the_engine(tmp_path):
    engine, ex = _engine(tmp_path)
    window = _window()

    async def go():
        await engine._live_start()
        oid = engine.paper.place(outcome="Up", token_id="tu", price=D("0.55"), shares=D("10"),
                                 best_ask=D("0.60"), bid_size_at_price=D("0"))
        window.orders["Up@0.55"] = oid
        await engine.paper.process_actions()
        ex.fill("X1", "10")
        await engine.paper.poll()
        for fill in engine.paper.drain_fills(set(window.tokens.values())):
            engine._apply_fill(window, fill, persist=False)
        engine.paper.release_after_fills()
        lot = engine.portfolio.markets[window.slug].outcomes["Up"]
        assert lot.shares == D("10") and lot.cost == D("5.5")
        assert engine.portfolio.reserved == 0 and engine.portfolio.check_invariants() == []
        rows = engine.ledger.conn.execute("SELECT mode, book FROM fills").fetchall()
        assert [(r["mode"], r["book"]) for r in rows] == [("live", "exchange")]
    try:
        asyncio.run(go())
    finally:
        _stop(engine)


# ---- Telegram control of the real account ------------------------------------

def test_telegram_switches_real_trading_on_only_after_confirmation(tmp_path):
    from bot.telegram_ctl import TelegramController

    engine, ex = _engine(tmp_path)
    paper = TradingEngine(BotConfig(db_path=str(tmp_path / "paper.db"), strategy="maker_ladder"))

    async def go():
        await engine._live_start()
        ctl = TelegramController(paper, live=engine)
        menu, kb = await ctl.handle("menu", callback=True)
        assert "Реальный счёт" in menu and "выключен" in menu and "lv" in str(kb)
        text, kb = await ctl.handle("lv:on", callback=True)
        assert "НАСТОЯЩИМИ" in text and engine.paused, "nothing happens before the confirmation"
        token = next(b["callback_data"] for row in kb["inline_keyboard"] for b in row
                     if b["callback_data"].startswith("ok:"))
        text, _ = await ctl.handle(token, callback=True)
        assert "включены" in text and not engine.paused
        text, _ = await ctl.handle("lv:off", callback=True)
        assert engine.paused and "выключена" in text
        await asyncio.sleep(0)
    try:
        asyncio.run(go())
    finally:
        paper.ledger.close()
        _stop(engine)


def test_telegram_without_a_real_account_explains_how_to_set_it_up(tmp_path):
    from bot.telegram_ctl import TelegramController

    paper = TradingEngine(BotConfig(db_path=str(tmp_path / "paper.db"), strategy="maker_ladder"))
    try:
        text, _ = asyncio.run(TelegramController(paper).handle("lv", callback=True))
        assert "не настроен" in text and "LIVE_ENABLED" in text
        menu, _ = asyncio.run(TelegramController(paper).handle("menu", callback=True))
        assert "Реальный счёт" not in menu
    finally:
        paper.ledger.close()


def test_broker_calls_match_the_official_sdk():
    """Parameter names used by LiveBroker exist in polymarket-client (if installed)."""
    import inspect

    import pytest
    sdk = pytest.importorskip("polymarket")
    client = sdk.AsyncSecureClient
    expected = {
        "place_limit_order": {"token_id", "price", "size", "side", "post_only"},
        "cancel_order": {"order_id"},
        "cancel_all": set(),
        "list_open_orders": set(),
        "get_order": {"order_id"},
        "send_order_heartbeat": {"heartbeat_id"},
        "merge_positions": {"condition_id", "amount"},
        "redeem_positions": {"condition_id"},
        "get_balance_allowance": {"asset_type"},
        "get_trading_approvals_state": set(),
        "setup_trading_approvals": set(),
        "get_closed_only_mode": set(),
    }
    for name, params in expected.items():
        sig = inspect.signature(getattr(client, name))
        assert params <= set(sig.parameters), (name, sig)
    create = inspect.signature(client.create)
    assert {"private_key", "wallet", "api_key"} <= set(create.parameters)
    assert {"key", "address"} <= set(inspect.signature(sdk.RelayerApiKey).parameters)


def test_missing_trading_approvals_are_granted_on_connect(tmp_path):
    engine, ex = _engine(tmp_path)
    ex.approved = False
    try:
        asyncio.run(engine._live_start())
        assert ("approve",) in ex.calls and engine._live_error == ""
    finally:
        _stop(engine)


def test_connection_error_never_echoes_a_credential(tmp_path):
    engine, ex = _engine(tmp_path)

    async def broken(**kwargs):
        raise RuntimeError(f"bad key {kwargs['private_key']} / {kwargs['relayer_api_key']}")
    engine._live_client_factory = broken
    try:
        asyncio.run(engine._live_start())
        assert engine.paused and "подключение" in engine._live_error
        assert SECRET not in engine._live_error and "relayer-secret" not in engine._live_error
        assert not any(SECRET in e for e in engine.errors + engine.events)
    finally:
        _stop(engine)


def test_share_quantity_is_rounded_down_to_two_decimals():
    broker, ex, port = _broker()
    broker.place(outcome="Up", token_id="tok", price=D("0.60"), shares=D("7.339"),
                 best_ask=D("0.62"), bid_size_at_price=D("0"))
    asyncio.run(broker.process_actions())
    assert ex.calls[0][3] == "7.33" and port.reserved == D("4.398")


def test_sdk_environment_can_use_another_polygon_rpc():
    import pytest
    pytest.importorskip("polymarket")
    from bot.live_broker import production_environment

    env = production_environment("https://polygon-bor-rpc.publicnode.com")
    assert env.name == "production" and env._config.rpc_url == "https://polygon-bor-rpc.publicnode.com"
    assert env._config.clob_url == production_environment()._config.clob_url
    assert production_environment(None)._config.rpc_url == "https://polygon.drpc.org"


def test_rpc_is_picked_by_chain_id():
    from bot.live_broker import pick_rpc

    class _Resp:
        def __init__(self, status, body):
            self.status, self.body = status, body

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def json(self, content_type=None):
            return self.body

    class _Session:
        def __init__(self):
            self.seen = []

        def post(self, url, json=None, timeout=None):
            self.seen.append(url)
            if "bad" in url:
                return _Resp(400, {})
            if "eth" in url:
                return _Resp(200, {"result": "0x1"})  # wrong chain
            return _Resp(200, {"result": "0x89"})
    session = _Session()
    picked = asyncio.run(pick_rpc(session, ["https://bad.example", "https://eth.example", "https://good.example"]))
    assert picked == "https://good.example" and len(session.seen) == 3


def test_closed_only_account_cannot_be_switched_on(tmp_path):
    engine, ex = _engine(tmp_path)
    ex.closed_only = True
    try:
        asyncio.run(engine._live_start())
        assert "только закрытие" in engine._live_error
        assert engine.live_view()["restrictions"]["closed_only"] is True
        engine.resume()
        assert engine.paused
    finally:
        _stop(engine)


def test_unrestricted_account_reports_no_restrictions(tmp_path):
    engine, ex = _engine(tmp_path)
    try:
        asyncio.run(engine._live_start())
        assert engine._live_error == "" and engine.live_view()["restrictions"]["closed_only"] is False
    finally:
        _stop(engine)


# ---- full Telegram control of the real account (owner request 03.12) ----------

def _buttons(kb):
    return [b["callback_data"] for row in kb["inline_keyboard"] for b in row]


def _confirm_token(kb):
    return next(d for d in _buttons(kb) if d.startswith("ok:"))


def test_main_menu_switches_real_on_and_back_to_paper_with_one_tap(tmp_path):
    from bot.telegram_ctl import TelegramController

    engine, ex = _engine(tmp_path)
    paper = TradingEngine(BotConfig(db_path=str(tmp_path / "paper.db"), strategy="maker_ladder"))

    async def go():
        await engine._live_start()
        ctl = TelegramController(paper, live=engine)
        menu, kb = await ctl.handle("m", callback=True)
        assert _buttons(kb)[:2] == ["lv:on", "lv:off"] and "учебные деньги" in menu
        text, kb = await ctl.handle("lv:on", callback=True)
        assert engine.paused
        text, _ = await ctl.handle(_confirm_token(kb), callback=True)
        assert not engine.paused, "real trading starts right after ✅"
        menu, kb = await ctl.handle("m", callback=True)
        assert "Режим: 💵 <b>РЕАЛЬНЫЕ деньги</b>" in menu and _buttons(kb)[:2] == ["lv:on", "lv:off"]
        text, _ = await ctl.handle("lv:on", callback=True)
        assert "уже включён" in text, "pressing «включить» again only says so"
        text, kb = await ctl.handle("lv:off", callback=True)
        assert engine.paused and "выключен" in text
        await ctl.switch.tick()
        menu, kb = await ctl.handle("m", callback=True)
        assert _buttons(kb)[:2] == ["lv:on", "lv:off"] and "учебные деньги" in menu
        assert "РЕАЛЬНЫЕ деньги" not in menu
        text, _ = await ctl.handle("lv:off", callback=True)
        assert "уже выключен" in text, "pressing «выключить» again only says so"
        await asyncio.sleep(0)
    try:
        asyncio.run(go())
    finally:
        paper.ledger.close()
        _stop(engine)


def test_real_account_screens_stay_on_the_real_account(tmp_path):
    from bot.telegram_ctl import TelegramController

    engine, ex = _engine(tmp_path)
    paper = TradingEngine(BotConfig(db_path=str(tmp_path / "paper.db"), strategy="maker_ladder"))

    async def go():
        await engine._live_start()
        ctl = TelegramController(paper, live=engine)
        for route in ("lv:pos:0", "lv:h:all:d:0", "lv:hl", "lv:set"):
            text, kb = await ctl.handle(route, callback=True)
            data = _buttons(kb)
            assert "lv" in data, route
            assert not any(d.split(":")[0] in ("pos", "pd", "h", "si", "set", "hl") for d in data), (route, data)
        assert ctl.engine is paper
        await asyncio.sleep(0)
    try:
        asyncio.run(go())
    finally:
        paper.ledger.close()
        _stop(engine)


def test_real_limits_are_percentages_of_the_exchange_balance(tmp_path):
    from bot.telegram_ctl import TelegramController

    engine, ex = _engine(tmp_path)
    paper = TradingEngine(BotConfig(db_path=str(tmp_path / "paper.db"), strategy="maker_ladder"))
    paper_cap = paper.cfg.max_window_risk_usd

    async def go():
        await engine._live_start()
        assert engine.live_view()["base"] == "100.000000" or D(engine.live_view()["base"]) == 100
        await ctl.handle("lv:si:live_window_pct", callback=True)
        text, _ = await ctl.handle("90")
        assert "Допустимо" in text and engine.cfg.live_window_pct != 90
        text, kb = await ctl.handle("15")
        assert engine.cfg.live_window_pct != 15, "nothing changes before ✅"
        text, _ = await ctl.handle(_confirm_token(kb), callback=True)
        assert "реального счёта" in text
        assert engine.cfg.live_window_pct == 15 and engine.cfg.max_window_risk_usd == 15
        assert paper.cfg.max_window_risk_usd == paper_cap
        text, _ = await ctl.handle("lv:si:capital", callback=True)
        assert "Сколько ставит реальный счёт" in text, "capital is never edited from Telegram"
        await asyncio.sleep(0)
    ctl = TelegramController(paper, live=engine)
    try:
        asyncio.run(go())
    finally:
        paper.ledger.close()
        _stop(engine)


def test_capital_and_limits_follow_the_exchange_balance(tmp_path):
    """No LIVE_CAPITAL_USD: the bot works with whatever is on the exchange,
    in the paper bot's proportions, with floors for the exchange minimum."""
    engine, ex = _engine(tmp_path, balance="0")

    async def go():
        await engine._live_start()
        assert engine.live_view()["unfunded"] and engine.paused
        assert engine.portfolio.initial_cash == 0
        ex.balance = 1000 * 10**6                      # owner deposits $1000
        await engine._live_reconcile()                 # stopped and idle: taken at once
        assert engine.portfolio.initial_cash == D("1000") and engine.portfolio.cash == D("1000")
        assert not engine.live_view()["unfunded"] and engine._live_error == ""
        cfg = engine.cfg
        assert cfg.max_window_risk_usd == round(max(1000 * cfg.live_window_pct / 100, 10), 2)
        assert cfg.max_total_exposure_usd >= 3 * cfg.max_window_risk_usd
        assert cfg.max_daily_loss_usd == 200
        assert engine.portfolio.realized == 0, "a deposit is not profit"
        engine.resume()
        ex.balance += 500 * 10**6                      # deposit while trading
        await engine._live_reconcile()
        await engine._live_reconcile()
        assert engine.portfolio.initial_cash == D("1000"), "two looks are not enough"
        await engine._live_reconcile()
        assert engine.portfolio.initial_cash == D("1500") and not engine.paused
        engine.pause()
        await asyncio.sleep(0)
        ex.balance -= 300 * 10**6                      # withdrawal while stopped
        await engine._live_reconcile()
        assert engine.portfolio.initial_cash == D("1200") and engine.portfolio.realized == 0
        assert engine.portfolio.check_invariants() == []
    try:
        asyncio.run(go())
    finally:
        _stop(engine)


def test_small_balance_still_fits_the_exchange_minimum(tmp_path):
    engine, ex = _engine(tmp_path, balance="60")
    try:
        asyncio.run(engine._live_start())
        cfg = engine.cfg
        assert cfg.max_window_risk_usd == 10 or cfg.max_window_risk_usd == 15
        assert cfg.max_window_risk_usd <= 60 * 0.25 and cfg.order_clip_usd >= 3
        assert cfg.max_total_exposure_usd <= 48
    finally:
        _stop(engine)


def test_ceiling_keeps_extra_money_out_of_the_bot(tmp_path):
    engine, ex = _engine(tmp_path, balance="500")
    engine.cfg.live_capital_usd = 200
    try:
        asyncio.run(engine._live_reconcile(initial=True))
        assert engine.portfolio.initial_cash == D("200") and engine._live_offset == D("300")
    finally:
        _stop(engine)


def test_money_vanishing_while_trading_stops_and_needs_the_owner(tmp_path):
    engine, ex = _engine(tmp_path, balance="100")

    async def go():
        await engine._live_start()
        engine.resume()
        ex.balance -= 30 * 10**6
        for _ in range(3):
            await engine._live_reconcile()
        assert engine.paused and engine.live_view()["drift_stop"]
        await engine._live_reconcile()
        assert engine.portfolio.initial_cash == D("100"), "a mismatch is never booked as a withdrawal by itself"
        await engine.live_accept_balance()
        assert engine.portfolio.initial_cash == D("70") and engine._live_error == ""
        await asyncio.sleep(0)
    try:
        asyncio.run(go())
    finally:
        _stop(engine)


def test_restart_remembers_real_was_on_but_starts_stopped(tmp_path):
    from bot import tg_views as v

    engine, ex = _engine(tmp_path)

    async def first():
        await engine._live_start()
        assert engine.live_was_on is False
        engine.resume()
        await asyncio.sleep(0)
    asyncio.run(first())
    db = engine.cfg.db_path
    _stop(engine)

    again, ex2 = _engine(tmp_path)
    assert again.cfg.db_path == db

    async def second():
        await again._live_start()
        assert again.paused, "a restart never resumes real trading"
        assert again.live_was_on and again.live_view()["was_on"]
        text, kb = v.live_restart_notice(again.live_view())
        assert "были ВКЛЮЧЕНЫ" in text and "lv:on" in _buttons(kb)
        again.pause()
        await asyncio.sleep(0)
    try:
        asyncio.run(second())
        assert again.ledger.get_flag("live_armed") is False
    finally:
        _stop(again)


def test_unfunded_account_waits_instead_of_erroring_and_notices_a_top_up(tmp_path):
    engine, ex = _engine(tmp_path, balance="0")

    async def go():
        await engine._live_start()
        view = engine.live_view()
        assert view["unfunded"] and engine.paused
        live = next(c for c in engine.health()["components"] if c["name"] == "live")
        assert live["status"] == "waiting"
        ex.balance = 100 * 10**6  # owner deposits
        await engine._live_reconcile()
        assert not engine.live_view()["unfunded"] and engine._live_error == ""
        engine.resume()
        assert not engine.paused
        engine.pause()
        await asyncio.sleep(0)
    try:
        asyncio.run(go())
    finally:
        _stop(engine)


def test_live_notes_are_marked_as_real(tmp_path):
    from bot.telegram_ctl import TelegramController

    paper = TradingEngine(BotConfig(db_path=str(tmp_path / "paper.db"), strategy="maker_ladder"))
    ctl = TelegramController(paper)
    ctl.enabled = True
    try:
        asyncio.run(ctl.notify_live("Торговля включена"))
        text = ctl._out.get_nowait()[0]
        assert text.startswith("💵 РЕАЛ · ")
    finally:
        paper.ledger.close()


def test_transient_exchange_disconnect_is_reported_plainly():
    broker = _broker()[0]
    broker._error("poll: ConnectionTerminated: error_code:0, last_stream_id:39999")
    assert "кратковременный обрыв" in broker.errors[-1]


def test_mode_switch_is_always_on_the_main_screen(tmp_path):
    from bot.telegram_ctl import TelegramController

    engine, ex = _engine(tmp_path, balance="0")
    paper = TradingEngine(BotConfig(db_path=str(tmp_path / "paper.db"), strategy="maker_ladder"))

    async def go():
        await engine._live_start()
        ctl = TelegramController(paper, live=engine)
        menu, kb = await ctl.handle("m", callback=True)
        first, second = kb["inline_keyboard"][0][:2]
        assert first["callback_data"] == "lv:on" and first["text"] == "▶️ Включить реальный счёт"
        assert second["callback_data"] == "lv:off" and second["text"] == "⏹ Выключить реальный счёт"
        text, kb = await ctl.handle("lv:on", callback=True)
        assert "НЕ включён" in text and "$25.00" in text and "пополните" in text.lower() and engine.paused
        assert "Пополните счёт" in ctl._alert, "the refusal pops up over the chat"
        assert not any(d.startswith("ok:") for d in _buttons(kb)), "no confirmation offered without money"
        ex.balance = 100 * 10**6
        await engine._live_reconcile()
        text, kb = await ctl.handle("lv:on", callback=True)
        await ctl.handle(_confirm_token(kb), callback=True)
        menu, kb = await ctl.handle("m", callback=True)
        assert [b["callback_data"] for b in kb["inline_keyboard"][0]] == ["lv:on", "lv:off"]
        text, _ = await ctl.handle("lv:off", callback=True)
        assert engine.paused and "выключена" in text
        await asyncio.sleep(0)
    try:
        asyncio.run(go())
    finally:
        paper.ledger.close()
        _stop(engine)


def test_unsettled_fills_are_never_taken_for_a_deposit(tmp_path):
    """A matched fill leaves the book before it leaves the wallet on chain:
    a surplus that changes from check to check, or follows fresh fills, is not money in."""
    engine, ex = _engine(tmp_path, balance="1000")

    async def go():
        await engine._live_start()
        engine.resume()
        for surplus in (3, 7, 2, 9, 4, 6):
            ex.balance = (1000 + surplus) * 10**6
            await engine._live_reconcile()
        assert engine.portfolio.initial_cash == D("1000")
        engine.paper.last_fill_at = __import__("time").time()   # fills keep coming
        for _ in range(4):
            ex.balance = 1005 * 10**6
            await engine._live_reconcile()
        assert engine.portfolio.initial_cash == D("1000")
        engine.pause()
        await asyncio.sleep(0)
    try:
        asyncio.run(go())
    finally:
        _stop(engine)


def test_emergency_stop_never_forgets_an_order_on_the_wire():
    broker, ex, port = _broker()
    gate = asyncio.Event()
    real_place = ex.place_limit_order

    async def slow_place(**kwargs):
        await gate.wait()
        return await real_place(**kwargs)
    ex.place_limit_order = slow_place

    async def go():
        oid = _place(broker)
        submit = asyncio.create_task(broker.process_actions())
        await asyncio.sleep(0)               # request is on the wire
        stop = asyncio.create_task(broker.cancel_everything())
        await asyncio.sleep(0)
        gate.set()                           # exchange accepts it after cancel_all
        await submit
        await stop
        exchange_id = broker.state[oid].exchange_id
        assert exchange_id and broker.state[oid].cancel_sent, "accepted late order is cancelled at once"
        assert ("cancel", exchange_id) in ex.calls
    asyncio.run(go())


def test_failed_connection_is_retried_without_switching_trading_on(tmp_path):
    engine, ex = _engine(tmp_path)
    engine.LIVE_RETRY_S = 0.01
    attempts = []

    async def flaky(**kwargs):
        attempts.append(1)
        if len(attempts) < 3:
            raise ConnectionError("exchange down")
        return ex
    engine._live_client_factory = flaky
    engine.paper.client = None

    async def go():
        await engine._live_start()
        assert engine.paper.client is None and "подключение" in engine._live_error
        for _ in range(100):
            if engine.paper.client is not None:
                break
            await asyncio.sleep(0.01)
        assert len(attempts) == 3 and engine.paper.client is ex
        assert engine._live_error == "" and engine.paused, "reconnecting never trades by itself"
    try:
        asyncio.run(go())
    finally:
        _stop(engine)


def test_last_fills_are_booked_on_shutdown(tmp_path):
    engine, ex = _engine(tmp_path)
    window = _window()
    engine.windows[window.slug] = window

    async def go():
        await engine._live_start()
        engine.resume()
        oid = engine.paper.place(outcome="Up", token_id="tu", price=D("0.40"), shares=D("10"),
                                 best_ask=D("0.45"), bid_size_at_price=D("0"), condition_id="0xc")
        await engine.paper.process_actions()
        ex.fill(engine.paper.state[oid].exchange_id, "10")    # filled as we shut down
        engine._tasks = []
        await engine.stop()
    asyncio.run(go())
    book = engine.portfolio.markets[window.slug]
    assert book.outcomes["Up"].shares == D("10"), "the last fill reached the books before closing"
    assert engine.portfolio.reserved == 0 and engine.portfolio.check_invariants() == []


def test_pasted_wallet_address_does_nothing_in_maker_mode(tmp_path):
    from bot.telegram_ctl import TelegramController

    paper = TradingEngine(BotConfig(db_path=str(tmp_path / "paper.db"), strategy="maker_ladder"))
    try:
        ctl = TelegramController(paper)
        for text in ("0x" + "1" * 40, "/addwallet 0x" + "1" * 40):
            reply, kb = asyncio.run(ctl.handle(text))
            assert "Переключить копирование" not in reply and "PolyBot" in reply
    finally:
        paper.ledger.close()


def test_refusal_to_switch_real_on_pops_up_as_an_alert(tmp_path):
    from bot.telegram_ctl import TelegramController

    engine, ex = _engine(tmp_path, balance="0")
    paper = TradingEngine(BotConfig(db_path=str(tmp_path / "paper.db"), strategy="maker_ladder"))

    class Ctl(TelegramController):
        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            self.answers, self.sent = [], []

        async def _answer(self, callback_id, text="", alert=False):
            self.answers.append((text, alert))

        async def send(self, text, keyboard=None, *, edit_id=None, html=True):
            self.sent.append(text)

    async def go():
        await engine._live_start()
        ctl = Ctl(paper, live=engine)
        ctl.chat_id = "1"
        cb = {"callback_query": {"id": "q", "data": "lv:on", "message": {"message_id": 5, "chat": {"id": 1}}}}
        await ctl._dispatch(cb)
        text, alert = ctl.answers[-1]
        assert alert and "не включён" in text and "$25.00" in text
        assert ctl.sent[-1].startswith("⛔ <b>Реальный счёт НЕ включён</b>")
        cb["callback_query"]["data"] = "m"
        await ctl._dispatch(cb)
        assert ctl.answers[-1] == ("Обновлено", False), "an ordinary button does not pop up"
        await asyncio.sleep(0)
    try:
        asyncio.run(go())
    finally:
        paper.ledger.close()
        _stop(engine)
