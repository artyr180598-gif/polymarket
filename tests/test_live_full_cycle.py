"""Real-money accounting, end to end, against an exchange that moves money.

The fake exchange here keeps the account's collateral and share balances the
way Polymarket does: a matched BUY takes the collateral and credits shares at
the order's price, a merge burns one share of each side for $1, a payout
burns the shares and pays $1 per winning share. After every step the bot's
books (cash + money in orders, shares per outcome) must equal the exchange,
and the 30-second balance check must never see a mismatch.
"""

from __future__ import annotations

import asyncio
from decimal import Decimal
from types import SimpleNamespace

from bot.engine import TradingEngine, Window
from bot.config import BotConfig

from tests.test_live_broker import SECRET, FakeExchange, _Handle

D = Decimal
U = 10**6


class MoneyExchange(FakeExchange):
    """FakeExchange that also moves collateral and shares."""

    def __init__(self, balance_usd="100"):
        super().__init__(balance_usd)
        self.shares: dict[str, Decimal] = {}
        self.meta: dict[str, tuple[str, Decimal]] = {}
        self.markets: dict[str, tuple[str, str]] = {}
        self.winner: dict[str, str] = {}
        self.fill_on_cancel: dict[str, Decimal] = {}

    async def place_limit_order(self, *, token_id, price, size, side, post_only):
        response = await super().place_limit_order(token_id=token_id, price=price, size=size,
                                                   side=side, post_only=post_only)
        if getattr(response, "ok", False):
            self.meta[response.order_id] = (token_id, D(price))
        return response

    def fill(self, oid, shares):
        token, price = self.meta[oid]
        shares = D(shares)
        super().fill(oid, shares)
        self.balance -= int(shares * price * U)
        self.shares[token] = self.shares.get(token, D(0)) + shares

    async def cancel_order(self, *, order_id):
        # A match that lands while the cancel is on its way still counts.
        late = self.fill_on_cancel.pop(order_id, None)
        if late and self.orders[order_id]["status"] == "LIVE":
            self.fill(order_id, late)
        await super().cancel_order(order_id=order_id)

    async def merge_positions(self, *, condition_id, amount):
        up, down = self.markets[condition_id]
        pairs = D(amount) / U
        assert self.shares.get(up, 0) >= pairs and self.shares.get(down, 0) >= pairs, "merge beyond holdings"
        self.shares[up] -= pairs
        self.shares[down] -= pairs
        self.balance += amount
        return _Handle(self.tx, ("merge", condition_id, amount))

    async def redeem_positions(self, *, condition_id):
        for token in self.markets[condition_id]:
            held = self.shares.pop(token, D(0))
            if token == self.winner[condition_id]:
                self.balance += int(held * U)
        return _Handle(self.tx, ("redeem", condition_id))

    def usd(self) -> Decimal:
        return D(self.balance) / U


def _engine(tmp_path, ex):
    cfg = BotConfig(db_path=str(tmp_path / "live.db"), strategy="maker_ladder", live_enabled=True,
                    polymarket_deposit_wallet="0xW", polymarket_private_key=SECRET,
                    polymarket_relayer_api_key="relayer-secret", polymarket_relayer_address="0xR",
                    ).live_config()
    engine = TradingEngine(cfg)

    async def factory(**_kwargs):
        return ex
    engine._live_client_factory = factory
    engine._tasks = []
    engine.running = True
    return engine


def _window(n: int, cond: str) -> Window:
    import time as _t
    start = int(_t.time()) - 600 - n * 300
    return Window(slug=f"btc-updown-5m-{start}", asset="BTC", timeframe="5m", condition_id=cond,
                  tokens={"Up": f"{cond}u", "Down": f"{cond}d"}, start_ts=start, end_ts=start + 300,
                  tick=D("0.01"), min_shares=D("5"), fee_rate=D("0"), fee_exponent=D("1"))


async def _sync(engine, window):
    """One pass of what the engine loop does with exchange fills."""
    await engine.paper.process_actions()
    await engine.paper.poll()
    for fill in engine.paper.drain_fills(set(window.tokens.values())):
        engine._apply_fill(window, fill, persist=False)
    engine.paper.release_after_fills()


def _assert_books_equal_exchange(engine, ex):
    port = engine.portfolio
    assert port.check_invariants() == []
    assert port.cash + port.reserved == ex.usd(), (port.cash, port.reserved, ex.usd())
    for slug, book in port.markets.items():
        for outcome, lot in book.outcomes.items():
            token = f"{book.condition_id}{'u' if outcome == 'Up' else 'd'}"
            assert lot.shares == ex.shares.get(token, D(0)), (slug, outcome, lot.shares, ex.shares.get(token))


def test_full_real_money_cycle_books_match_the_exchange_at_every_step(tmp_path):
    ex = MoneyExchange("100")
    engine = _engine(tmp_path, ex)
    win, lose = _window(0, "0xa"), _window(1, "0xb")
    for w in (win, lose):
        ex.markets[w.condition_id] = (w.tokens["Up"], w.tokens["Down"])
        engine.windows[w.slug] = w
    ex.winner["0xa"] = "0xau"
    ex.winner["0xb"] = "0xbu"   # we end up holding only Down there: a loss

    winners = {win.slug: "Up", lose.slug: "Up"}

    async def official(window):
        return winners[window.slug]
    engine._official_winner = official

    async def checks(equal=True):
        for _ in range(4):
            await engine._live_reconcile()
        assert not engine._live_drift_stop and engine._live_mismatch == 0, engine._live_error
        assert not engine.paused
        if equal:
            _assert_books_equal_exchange(engine, ex)

    async def go():
        await engine._live_start()
        assert engine._live_error == "" and engine.portfolio.cash == D("100")
        engine._session = object()  # results are looked up (mocked below)
        engine.resume()
        assert not engine.paused

        # Market A: Up 10 @ 0.40 fills fully, Down 10 @ 0.50 fills 6, then 2
        # more while our cancel is on its way.
        up = engine.paper.place(outcome="Up", token_id="0xau", price=D("0.40"), shares=D("10"),
                                best_ask=D("0.45"), bid_size_at_price=D("0"), condition_id="0xa")
        down = engine.paper.place(outcome="Down", token_id="0xad", price=D("0.50"), shares=D("10"),
                                  best_ask=D("0.55"), bid_size_at_price=D("0"), condition_id="0xa")
        win.orders["Up@0.40"], win.orders["Down@0.50"] = up, down
        await _sync(engine, win)
        assert engine.portfolio.reserved == D("9.00"), "both orders hold their money"
        await checks()

        ex.fill("X1", "10")
        ex.fill("X2", "6")
        await _sync(engine, win)
        await checks()

        ex.fill_on_cancel["X2"] = D("2")
        engine._cancel_window(win)
        await _sync(engine, win)
        assert not engine.paper.orders and not engine.paper.ghosts and engine.portfolio.reserved == 0
        lots = engine.portfolio.markets[win.slug].outcomes
        assert lots["Up"].shares == D("10") and lots["Down"].shares == D("8")
        await checks()

        # Market B: only Down fills, 5 @ 0.30; it loses.
        b = engine.paper.place(outcome="Down", token_id="0xbd", price=D("0.30"), shares=D("5"),
                               best_ask=D("0.35"), bid_size_at_price=D("0"), condition_id="0xb")
        lose.orders["Down@0.30"] = b
        await _sync(engine, lose)
        ex.fill("X3", "5")
        await _sync(engine, lose)
        await checks()

        # Pairs are exchanged for $1 on chain, then booked.
        assert await engine._merge(win) == 0
        await win.live_merge_task
        assert ex.tx[-1] == ("merge", "0xa", 8 * U)
        base = engine._live_base()
        await checks(equal=False)  # chain already paid, books not yet: never a deposit, never a stop
        assert engine._live_base() == base, "the merge money was not taken for a deposit"
        pnl = await engine._merge(win)
        assert pnl == D("0.80"), "8 pairs cost 8 × (0.40 + 0.50) = $7.20, returned $8"
        await checks()

        # Results: payout collected on chain first, then booked.
        for w in (win, lose):
            await engine._resolve(w)
            assert not w.resolved
            await w.live_redeem_task
            await checks(equal=False)  # paid on chain, booked on the next pass
            await engine._resolve(w)
            assert w.resolved, w.slug
            await checks()

        port = engine.portfolio
        assert port.markets[win.slug].realized == D("0.80") + D("2") - D("0.80")  # merge + 2 × $1 − 2 × 0.40
        assert port.markets[lose.slug].realized == D("-1.50")
        assert port.realized == D("0.50")
        assert port.cash == ex.usd() == D("100.50") and port.reserved == 0
        assert all(lot.shares == 0 for book in port.markets.values() for lot in book.outcomes.values())
        assert not engine.paused, "a clean cycle never stops real trading"
        engine.pause()
        await asyncio.sleep(0)

    try:
        asyncio.run(go())
    finally:
        for task in engine._tasks:
            task.cancel()
        engine.running = False
        engine.ledger.close()


def test_a_fill_the_bot_never_heard_of_stops_real_trading(tmp_path):
    """If the exchange spends money the books do not show, trading stops."""
    ex = MoneyExchange("100")
    engine = _engine(tmp_path, ex)

    async def go():
        await engine._live_start()
        engine.resume()
        ex.raise_next = True  # the placement answer is lost on the way back
        engine.paper.place(outcome="Up", token_id="0xcu", price=D("0.40"), shares=D("10"),
                           best_ask=D("0.45"), bid_size_at_price=D("0"), condition_id="0xc")
        await engine.paper.process_actions()
        assert engine.portfolio.reserved == 0
        # The exchange did take it after all and matched it before we saw it.
        ex.n += 1
        ex.orders["X1"] = {"id": "X1", "size_matched": D(0), "original_size": D(10), "status": "LIVE"}
        ex.meta["X1"] = ("0xcu", D("0.40"))
        ex.fill("X1", "6")
        await engine.paper.poll()
        assert ex.orders["X1"]["status"] == "CANCELED", "an order the books do not know is taken off"
        for _ in range(3):
            await engine._live_reconcile()
        assert engine.paused and engine._live_drift_stop and "расходится" in engine._live_error
        assert "на $2.40 меньше" in engine._live_error
        assert "без записи в учёте: 6 шт" in engine._live_error, engine._live_error
        await asyncio.sleep(0)

    try:
        asyncio.run(go())
    finally:
        for task in engine._tasks:
            task.cancel()
        engine.running = False
        engine.ledger.close()


def test_restart_with_open_bets_keeps_books_equal_to_the_exchange(tmp_path):
    """A restart in the middle: positions come back from the database, the
    exchange balance is taken as is, and the market still settles exactly."""
    ex = MoneyExchange("100")
    w = _window(0, "0xa")
    ex.markets["0xa"] = (w.tokens["Up"], w.tokens["Down"])
    ex.winner["0xa"] = "0xad"

    async def first():
        engine = _engine(tmp_path, ex)
        try:
            await engine._live_start()
            engine.resume()
            oid = engine.paper.place(outcome="Down", token_id="0xad", price=D("0.45"), shares=D("10"),
                                     best_ask=D("0.50"), bid_size_at_price=D("0"), condition_id="0xa")
            w.orders["Down@0.45"] = oid
            await _sync(engine, w)
            ex.fill("X1", "4")
            await _sync(engine, w)
            engine._persist()
            _assert_books_equal_exchange(engine, ex)
        finally:
            for task in engine._tasks:
                task.cancel()
            engine.running = False
            await asyncio.sleep(0)
            engine.ledger.close()

    asyncio.run(first())
    # The crash left the order resting; a restart cancels everything first.
    ex.fill("X1", "1")  # and it matched a bit more while the bot was down

    engine = _engine(tmp_path, ex)
    engine._release_stale_paper_locks()  # what start() does before connecting

    async def official(_w):
        return "Down"
    engine._official_winner = official

    async def second():
        assert engine.portfolio.reserved == 0, "start() frees locks of orders that did not survive"
        await engine._live_start()
        assert ("cancel_all",) in ex.calls[-5:] and engine.paused
        lot = engine.portfolio.markets[w.slug].outcomes["Down"]
        assert lot.shares == D("4"), "books from the database"
        assert ex.shares["0xad"] == D("5")
        assert engine.portfolio.cash == ex.usd(), "exchange cash is the truth on connect"
        engine._session = object()
        engine.windows[w.slug] = w
        w.orders.clear()
        await engine._resolve(w)
        await w.live_redeem_task
        await engine._resolve(w)
        assert w.resolved
        # 5 shares were paid on chain, only 4 were in the books: the extra
        # $1 shows up as money the books do not explain, never as profit.
        assert engine.portfolio.markets[w.slug].realized == D("4") - D("1.80")
        assert ex.usd() - engine.portfolio.cash == D("1.00")
        await asyncio.sleep(0)

    try:
        asyncio.run(second())
    finally:
        for task in engine._tasks:
            task.cancel()
        engine.running = False
        engine.ledger.close()
