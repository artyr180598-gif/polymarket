"""Paper ⇄ real money: one switch, careful stop, books checked against the exchange."""

from __future__ import annotations

import asyncio
from decimal import Decimal

from bot.config import BotConfig
from bot.engine import TradingEngine
from bot.telegram_ctl import TelegramController

from tests.test_live_full_cycle import MoneyExchange, _engine, _sync, _window

D = Decimal


def _buttons(kb):
    return [b["callback_data"] for row in kb["inline_keyboard"] for b in row]


def _confirm(kb):
    return next(d for d in _buttons(kb) if d.startswith("ok:"))


class _Setup:
    def __init__(self, tmp_path, balance="100"):
        self.ex = MoneyExchange(balance)
        self.live = _engine(tmp_path, self.ex)
        self.paper = TradingEngine(BotConfig(db_path=str(tmp_path / "paper.db"), strategy="maker_ladder"))
        self.twin = TradingEngine(BotConfig(db_path=str(tmp_path / "paper.db"),
                                            strategy="maker_ladder").cautious_config())
        self.paper.resume()
        self.twin.resume()
        self.ctl = TelegramController(self.paper, maker=self.twin, live=self.live)
        self.ctl.enabled = True
        self.switch = self.ctl.switch
        self.switch.notify = self.ctl.notify_switch
        self.paper.set_notifier(self.ctl.notify)
        self.live.set_notifier(self.ctl.notify_live)

    def chat(self):
        out = []
        while not self.ctl._out.empty():
            out.append(self.ctl._out.get_nowait()[0])
        return out

    def close(self):
        for task in self.live._tasks:
            task.cancel()
        self.live.running = False
        for engine in (self.live, self.paper, self.twin):
            engine.ledger.close()


async def _go_live(s):
    _, kb = await s.ctl.handle("lv:on", callback=True)
    text, _ = await s.ctl.handle(_confirm(kb), callback=True)
    return text


def test_real_on_holds_paper_and_off_waits_for_every_result_then_checks_the_balance(tmp_path):
    s = _Setup(tmp_path)
    w = _window(0, "0xa")
    s.ex.markets["0xa"] = (w.tokens["Up"], w.tokens["Down"])
    s.ex.winner["0xa"] = "0xau"
    s.live.windows[w.slug] = w

    async def official(_w):
        return "Up"
    s.live._official_winner = official

    async def go():
        await s.live._live_start()
        s.chat()
        text = await _go_live(s)
        assert "Учебные счета на паузе" in text and not s.live.paused
        assert s.switch.mode == "live"
        for engine in (s.paper, s.twin):
            assert engine.paused and engine.held and not engine.manual_pause, "on hold, not the owner's pause"

        # Only the real account talks to the chat now.
        s.paper._note("INFO", "учебная покупка", notify=True)
        s.live._note("INFO", "реальная покупка", notify=True)
        await asyncio.sleep(0)
        chat = s.chat()
        assert not any("учебная" in t for t in chat) and any("реальная" in t for t in chat), chat

        menu, kb = await s.ctl.handle("m", callback=True)
        assert "Режим: 💵 <b>РЕАЛЬНЫЕ деньги</b>" in menu and _buttons(kb)[:2] == ["lv:on", "lv:off"]
        assert "lv:buy" in _buttons(kb) and "lv:pos:0" in _buttons(kb) and "lv:bot" in _buttons(kb)
        status, status_kb = await s.ctl.handle("lv:bot", callback=True)
        assert "pause" not in _buttons(status_kb) and "resume" not in _buttons(status_kb), \
            "a paper pause button must never sit on a real screen"
        # The paper account cannot be switched on behind the real one's back.
        s.paper.resume()
        assert s.paper.paused

        # A real bet: bought 10 Up at 0.40, still running.
        oid = s.live.paper.place(outcome="Up", token_id="0xau", price=D("0.40"), shares=D("10"),
                                 best_ask=D("0.45"), bid_size_at_price=D("0"), condition_id="0xa")
        w.orders["Up@0.40"] = oid
        await _sync(s.live, w)
        s.ex.fill("X1", "6")
        await _sync(s.live, w)

        text, kb = await s.ctl.handle("lv:off", callback=True)
        assert s.live.paused and s.switch.mode == "stopping"
        assert "дождётся итога" in text
        await _sync(s.live, w)  # the cancel reaches the exchange
        await s.switch.tick()
        assert s.switch.mode == "stopping", "a bet is still open"
        assert s.paper.paused and s.paper.held
        menu, kb = await s.ctl.handle("m", callback=True)
        assert "реальный счёт выключается" in menu and "итог рынков: 1" in menu

        # The market ends and pays out on chain, then the books.
        s.live._session = object()
        await s.live._resolve(w)
        await w.live_redeem_task
        await s.switch.tick()
        assert s.switch.mode == "stopping", "paid on chain but not booked yet"
        await s.live._resolve(w)
        assert w.resolved
        await s.switch.tick()
        assert s.switch.mode == "paper"
        assert not s.paper.paused and not s.paper.held and not s.twin.paused
        assert s.live.portfolio.cash == s.ex.usd() == D("103.60")
        await asyncio.sleep(0)
        final = [t for t in s.chat() if "Все сделки рассчитаны" in t]
        assert final and "всё сходится до цента" in final[0] and "$103.60" in final[0], final
        assert "+$3.60" in final[0]
        assert not s.live.ledger.get_flag("mode_live") and not s.live.ledger.get_flag("mode_stopping")
        menu, kb = await s.ctl.handle("m", callback=True)
        assert _buttons(kb)[:2] == ["lv:on", "lv:off"] and "учебные деньги" in menu

    try:
        asyncio.run(go())
    finally:
        s.close()


def test_owner_pause_of_a_paper_account_survives_a_real_session(tmp_path):
    s = _Setup(tmp_path)

    async def go():
        await s.live._live_start()
        s.twin.pause()  # the owner paused the cautious account by hand
        await _go_live(s)
        s.ctl.switch.stop_live()
        await s.switch.tick()
        assert s.switch.mode == "paper"
        assert not s.paper.paused and s.twin.paused and s.twin.manual_pause

    try:
        asyncio.run(go())
    finally:
        s.close()


def test_switching_real_back_on_while_it_winds_down(tmp_path):
    s = _Setup(tmp_path)
    w = _window(0, "0xa")
    s.ex.markets["0xa"] = (w.tokens["Up"], w.tokens["Down"])

    async def go():
        await s.live._live_start()
        await _go_live(s)
        s.live.windows[w.slug] = w
        s.live.paper.place(outcome="Up", token_id="0xau", price=D("0.40"), shares=D("10"),
                           best_ask=D("0.45"), bid_size_at_price=D("0"), condition_id="0xa")
        await _sync(s.live, w)
        s.ex.fill("X1", "10")
        await _sync(s.live, w)
        await s.ctl.handle("lv:off", callback=True)
        assert s.switch.mode == "stopping"
        menu, kb = await s.ctl.handle("m", callback=True)
        assert "lv:on" in _buttons(kb)
        await _go_live(s)
        assert s.switch.mode == "live" and not s.live.paused and s.paper.held

    try:
        asyncio.run(go())
    finally:
        s.close()


def test_a_safety_stop_winds_down_the_same_careful_way(tmp_path):
    s = _Setup(tmp_path)

    async def go():
        await s.live._live_start()
        await _go_live(s)
        s.ex.balance -= 5 * 10**6  # money left the exchange without the bot
        for _ in range(3):
            await s.live._live_reconcile()
        assert s.live.paused and s.live._live_drift_stop
        await s.switch.tick()
        assert s.switch.mode == "stopping" and "расходится" in s.switch.reason
        await s.switch.tick()
        assert s.switch.mode == "stopping", "a mismatch is never closed silently"
        assert "Принять баланс" in s.switch.state()["check_error"]
        assert s.paper.held
        await asyncio.sleep(0)
        assert any("Реальная торговля остановлена" in t for t in s.chat())
        await s.live.live_accept_balance()
        await s.switch.tick()
        assert s.switch.mode == "paper" and not s.paper.paused

    try:
        asyncio.run(go())
    finally:
        s.close()


def test_restart_during_real_trading_settles_before_paper_comes_back(tmp_path):
    s = _Setup(tmp_path)

    async def go():
        await s.live._live_start()
        await _go_live(s)
        assert s.live.ledger.get_flag("mode_live")

    try:
        asyncio.run(go())
    finally:
        s.close()

    again = _Setup(tmp_path)

    async def second():
        await again.live._live_start()
        assert again.live.paused, "real money is always off after a restart"
        await again.switch.start()
        assert again.switch.mode == "stopping" and again.paper.held
        await again.switch.tick()
        assert again.switch.mode == "paper" and not again.paper.paused
        await again.switch.stop()

    try:
        asyncio.run(second())
    finally:
        again.close()


def test_without_a_connection_the_final_check_waits(tmp_path):
    s = _Setup(tmp_path)

    async def go():
        await s.live._live_start()
        await _go_live(s)
        s.switch.stop_live()
        client = s.live.paper.client
        s.live.paper.client = None
        await s.switch.tick()
        assert s.switch.mode == "stopping" and "нет связи" in s.switch.state()["check_error"]
        s.live.paper.client = client
        await s.switch.tick()
        assert s.switch.mode == "paper"

    try:
        asyncio.run(go())
    finally:
        s.close()
