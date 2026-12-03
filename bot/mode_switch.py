"""One switch between paper and real money.

* ``paper``    — the paper accounts trade; the real account is off.
* ``live``     — the real account trades; the paper accounts are on hold
                 (no new bets, their open bets still settle) and only the
                 real account's messages reach the chat.
* ``stopping`` — the owner switched real money off (or a safety stop did):
                 no new real bets, orders on the exchange are cancelled, and
                 every bet already bought waits for its market result
                 (pairs exchanged for $1, winners paid out on chain). Then
                 the books are compared with the exchange balance, the
                 result is reported, and the paper accounts start again.

The state is saved in the real account's database. After a restart the real
account is always off, so a saved ``live`` or ``stopping`` continues as
``stopping``: the paper accounts wait until the real bets are settled.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Awaitable, Callable

log = logging.getLogger(__name__)

PAPER, LIVE, STOPPING = "paper", "live", "stopping"


class ModeSwitch:
    POLL_S = 5.0

    def __init__(self, paper: list[Any], live: Any | None) -> None:
        self.paper = [engine for engine in paper if engine is not None]
        self.live = live
        self.mode = PAPER
        self.reason = ""
        self.since = 0.0
        self.last_final: dict[str, Any] | None = None
        self.notify: Callable[[str], Awaitable[None]] | None = None
        self._task: asyncio.Task | None = None
        self._check_error = ""

    # ---- saved state -----------------------------------------------------

    def _save(self) -> None:
        if self.live is None:
            return
        try:
            self.live.ledger.set_flag("mode_live", self.mode == LIVE)
            self.live.ledger.set_flag("mode_stopping", self.mode == STOPPING)
        except Exception as exc:  # noqa: BLE001
            log.warning("mode switch save: %s", exc)

    def _saved_mode(self) -> str:
        if self.live is None:
            return PAPER
        try:
            if self.live.ledger.get_flag("mode_live") or self.live.ledger.get_flag("mode_stopping"):
                return STOPPING
        except Exception:  # noqa: BLE001
            return PAPER
        return PAPER

    # ---- lifecycle -------------------------------------------------------

    async def start(self) -> None:
        if self.live is None:
            return
        if self._saved_mode() == STOPPING:
            # A restart switched real trading off: settle what it bought first.
            self._enter(STOPPING, "бот перезапустился — реальные деньги после перезапуска всегда выключены")
        self._task = asyncio.create_task(self._loop(), name="mode-switch")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            self._task = None

    async def _loop(self) -> None:
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                log.warning("mode switch: %s", exc)
            await asyncio.sleep(self.POLL_S)

    # ---- owner actions -----------------------------------------------------

    @property
    def real_active(self) -> bool:
        return self.mode in (LIVE, STOPPING)

    def go_live(self) -> tuple[bool, str]:
        """Switch real trading on; paper accounts go on hold only if it worked."""
        live = self.live
        if live is None:
            return False, "реальный счёт не настроен"
        live.resume()
        if live.paused:
            return False, (live._live_error or live.halt_reason or "реальная торговля не включилась")
        self._enter(LIVE, "")
        return True, ""

    def stop_live(self, reason: str = "выключено вами") -> None:
        """No new real bets; open ones settle, then paper trading comes back."""
        live = self.live
        if live is None:
            return
        if not live.paused:
            live.pause()
        if self.mode != PAPER:
            if self.mode == LIVE:
                self._enter(STOPPING, reason)
            return
        # Real money was not on. Still make sure nothing is left on the exchange.
        if live.live_wind_down()["done"]:
            return
        self._enter(STOPPING, reason)

    def _enter(self, mode: str, reason: str) -> None:
        self.mode = mode
        self.reason = reason
        self.since = time.time()
        self._check_error = ""
        if mode in (LIVE, STOPPING):
            for engine in self.paper:
                engine.hold()
        self._save()

    # ---- the watcher -------------------------------------------------------

    async def tick(self) -> None:
        live = self.live
        if live is None or self.mode == PAPER:
            return
        if self.mode == LIVE:
            if live.paused and not live.held:
                # A safety stop (balance mismatch, lost connection): same
                # careful way out as the owner's button.
                why = live._live_error or "реальная торговля остановлена"
                self._enter(STOPPING, why)
                await self._say("⏹ Реальная торговля остановлена: " + why + ".\n"
                                "Новых ставок нет. Уже купленное дождётся итога рынка, "
                                "потом бот сверит баланс и включит учебные счета.")
            return
        # STOPPING
        if not live.paused:
            # The owner switched real money back on while it was winding down.
            self._enter(LIVE, "")
            return
        state = live.live_wind_down()
        if not state["done"]:
            if state["orders"] and getattr(live.paper, "client", None) is not None:
                try:
                    await live.paper.cancel_everything()
                except Exception as exc:  # noqa: BLE001
                    log.warning("wind-down cancel: %s", exc)
            return
        if getattr(live.paper, "client", None) is None:
            self._check_error = "нет связи с биржей — сверка баланса повторится сама"
            return
        try:
            final = await live.live_final_check()
        except Exception as exc:  # noqa: BLE001
            self._check_error = f"сверка с биржей не прошла ({type(exc).__name__}) — повтор через несколько секунд"
            return
        if final.get("drift_stop"):
            self._check_error = "баланс биржи расходится с учётом — откройте «💵 Реальный счёт» → «✅ Принять баланс биржи»"
            return
        self.last_final = {**final, "at": time.time()}
        self.mode = PAPER
        self.reason = ""
        self._check_error = ""
        self._save()
        for engine in self.paper:
            engine.release_hold()
        await self._say(final_text(final))

    async def _say(self, text: str) -> None:
        if self.notify is None:
            return
        try:
            await self.notify(text)
        except Exception as exc:  # noqa: BLE001
            log.warning("mode switch notify: %s", exc)

    def state(self) -> dict[str, Any]:
        out: dict[str, Any] = {"mode": self.mode, "reason": self.reason, "since": self.since,
                               "check_error": self._check_error, "last_final": self.last_final}
        if self.live is not None and self.mode == STOPPING:
            out["wind_down"] = self.live.live_wind_down()
        return out


def final_text(final: dict[str, Any]) -> str:
    gap = float(final.get("gap") or 0)
    if gap == 0:
        check = "✅ Сверка с биржей: всё сходится до цента."
    else:
        word = "больше" if gap > 0 else "меньше"
        check = (f"⚠️ На бирже на ${abs(gap):.2f} {word}, чем в учёте. Разница записана как "
                 f"{'пополнение' if gap > 0 else 'вывод'} (не прибыль и не убыток).")
    pnl = float(final.get("pnl") or 0)
    sign = "+" if pnl >= 0 else "−"
    return ("⏹ Реальная торговля выключена. Все сделки рассчитаны.\n"
            f"💵 На бирже: ${float(final.get('balance') or 0):.2f}\n"
            f"📈 Итог реального счёта: {sign}${abs(pnl):.2f} · рынков {final.get('markets', 0)} "
            f"(в плюс {final.get('wins', 0)}, в минус {final.get('losses', 0)})\n"
            f"{check}\n"
            "Учебные счета снова работают.")
