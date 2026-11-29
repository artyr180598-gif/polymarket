"""Telegram menus. One screen per button, Russian, no trading jargon without a translation."""

from __future__ import annotations

import asyncio
import logging
from decimal import Decimal
from typing import Any

import aiohttp

from .engine import TradingEngine

log = logging.getLogger("polybot.telegram")


def _kb_main() -> dict:
    return {"inline_keyboard": [
        [{"text": "Обзор", "callback_data": "status"}, {"text": "Прибыль", "callback_data": "pnl"}],
        [{"text": "Позиции", "callback_data": "positions"}, {"text": "Сделки", "callback_data": "fills"}],
        [{"text": "Рынки", "callback_data": "markets"}, {"text": "Стратегия", "callback_data": "strategy"}],
        [{"text": "Кошельки", "callback_data": "wallets"}],
        [{"text": "ADAPTIVE", "callback_data": "mode_adaptive"}, {"text": "EXACT 1:1", "callback_data": "mode_exact"}],
        [{"text": "Старт", "callback_data": "resume"}, {"text": "Пауза", "callback_data": "pause"}, {"text": "Стоп", "callback_data": "kill"}],
        [{"text": "Ошибки", "callback_data": "errors"}, {"text": "Помощь", "callback_data": "help"}],
    ]}


def _kb_wallets(profiles: list[dict], active: str) -> dict:
    rows = []
    for profile in profiles[:20]:
        address = str(profile.get("address") or "").lower()
        short = address[:8] + "…" + address[-6:]
        prefix = "✓ " if address == active.lower() else ""
        mode = str(profile.get("size_mode") or "adaptive").upper()
        rows.append([{"text": f"{prefix}{short} · {mode}", "callback_data": "wallet:" + address}])
    rows.append([{"text": "➕ Добавить кошелёк", "callback_data": "wallet_add"}])
    rows.append([{"text": "Назад", "callback_data": "status"}])
    return {"inline_keyboard": rows}


def _kb_kill() -> dict:
    return {"inline_keyboard": [[
        {"text": "Да, снять заявки", "callback_data": "kill_confirm"},
        {"text": "Отмена", "callback_data": "status"},
    ]]}


def _money(value: Any) -> str:
    try:
        num = Decimal(str(value))
    except Exception:  # noqa: BLE001
        return "—"
    sign = "+" if num > 0 else ""
    return f"{sign}{num:.2f}"


class TelegramController:
    def __init__(self, engine: TradingEngine) -> None:
        self.engine = engine
        self.token = (engine.cfg.telegram_bot_token or "").strip()
        self.chat_id = str(engine.cfg.telegram_chat_id or "").strip()
        self.enabled = bool(self.token and self.chat_id)
        self._task: asyncio.Task | None = None
        self._running = False
        self._offset = 0
        self._session: aiohttp.ClientSession | None = None
        self._out: asyncio.Queue = asyncio.Queue()
        self._send_task: asyncio.Task | None = None
        self._awaiting_wallet = False

    @property
    def _base(self) -> str:
        return f"https://api.telegram.org/bot{self.token}"

    async def start(self) -> None:
        if not self.enabled:
            return
        self._running = True
        self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=40))
        self.engine.set_notifier(self.notify)
        self._send_task = asyncio.create_task(self._sender(), name="telegram_send")
        self._task = asyncio.create_task(self._poll(), name="telegram")
        await self.send("Бот запущен. Управление кнопками ниже.", keyboard=_kb_main())

    async def stop(self) -> None:
        self._running = False
        for task in (self._task, self._send_task):
            if task:
                task.cancel()
        for task in (self._task, self._send_task):
            if not task:
                continue
            try:
                await task
            except asyncio.CancelledError:
                pass
        if self._session:
            await self._session.close()
            self._session = None

    async def send(self, text: str, keyboard: dict | None = None) -> None:
        if not self.enabled:
            return
        await self._out.put(((text or "")[:4000], keyboard))

    async def _sender(self) -> None:
        """One message at a time. 429 and 502 back off instead of crashing."""
        while self._running:
            try:
                text, keyboard = await asyncio.wait_for(self._out.get(), timeout=1.0)
            except asyncio.TimeoutError:
                continue
            except asyncio.CancelledError:
                break
            delay = 1.2
            for attempt in range(4):
                if not self._session:
                    break
                payload: dict[str, Any] = {
                    "chat_id": self.chat_id,
                    "text": text,
                    "disable_web_page_preview": True,
                }
                if keyboard:
                    payload["reply_markup"] = keyboard
                try:
                    async with self._session.post(f"{self._base}/sendMessage", json=payload) as response:
                        if response.status == 200:
                            break
                        body = await response.text()
                        if response.status == 429:
                            wait = 5.0
                            try:
                                wait = float(response.headers.get("Retry-After") or 5)
                            except ValueError:
                                wait = 5.0
                            log.warning("telegram 429, sleep %.1fs", wait)
                            await asyncio.sleep(wait)
                            continue
                        if response.status in (500, 502, 503, 504) and attempt < 3:
                            log.warning("telegram %s, retry", response.status)
                            await asyncio.sleep(delay)
                            delay *= 2
                            continue
                        log.warning("telegram %s %s", response.status, body[:180])
                        break
                except Exception as exc:  # noqa: BLE001
                    log.warning("telegram send: %s", exc)
                    await asyncio.sleep(delay)
                    delay *= 2
            await asyncio.sleep(0.4)

    async def notify(self, text: str) -> None:
        # No keyboard on every fill: that was the 429 spam.
        await self.send(text, keyboard=None)

    async def _answer(self, callback_id: str) -> None:
        if not self._session or not callback_id:
            return
        try:
            await self._session.post(
                f"{self._base}/answerCallbackQuery",
                json={"callback_query_id": callback_id},
            )
        except Exception:  # noqa: BLE001
            pass

    def _status(self) -> str:
        snap = self.engine.snapshot() or {}
        state = "пауза" if snap.get("paused") else ("стоп риска" if snap.get("halt_reason") else "торгует")
        lines = [
            f"Состояние: {state}",
            f"Режим: {snap.get('mode', '')}",
            f"Стратегия: {snap.get('strategy_title', '')}",
            "",
            f"Капитал: ${_money(snap.get('equity')).lstrip('+')}",
            f"Свободно: ${_money(snap.get('cash')).lstrip('+')}",
            f"В заявках: ${_money(snap.get('reserved')).lstrip('+')}",
            f"Сегодня: ${_money(snap.get('day_pnl'))}",
            f"7 дней: ${_money(snap.get('pnl_7d'))}",
            f"За всё время: ${_money(snap.get('pnl_all'))}",
            f"Ребейт мейкера: ${_money(snap.get('maker_rebates'))}",
            f"Ребейт тейкера: ${_money(snap.get('taker_rebates'))}",
            f"Награды ликвидности: ${_money(snap.get('liquidity_rewards'))}",
        ]
        copy = snap.get("copy") or {}
        if copy:
            counters = copy.get("counters") or {}
            lines += [
                "",
                f"Копия кошелька: {str(copy.get('target_wallet') or '')[:10]}…",
                f"Размер: {str(copy.get('size_mode') or '').upper()} · опрос {copy.get('poll_s')} с",
                f"Скопировано: {counters.get('filled', 0)}"
                f" · частично {counters.get('partial', 0)}"
                f" · пропущено {counters.get('skipped', 0)}",
                f"В очереди: {copy.get('pending', 0)}"
                f" · задержка {copy.get('last_lag_s', 0)} с",
            ]
        if snap.get("halt_reason"):
            lines.append(f"Причина стопа: {snap.get('halt_reason')}")
        windows = snap.get("windows") or []
        lines.append(f"Окон в работе: {len(windows)}")
        return "\n".join(lines)

    def _pnl(self) -> str:
        snap = self.engine.snapshot() or {}
        stats = snap.get("stats") or {}
        edge = snap.get("edge") or {}
        coverage = snap.get("mark_coverage") or {}
        capital_title = "Капитал сейчас" if not coverage.get("entry_fallback") else "Капитал (неполная оценка)"
        lines = [
            "Прибыль и убыток",
            f"Старт: ${_money(snap.get('initial')).lstrip('+')}",
            f"{capital_title}: ${_money(snap.get('equity')).lstrip('+')}",
            f"Реализовано (сделки): ${_money(snap.get('realized'))}",
            f"Нереализовано (бид/кэш; без цены — по входу): ${_money(snap.get('unrealized'))}",
            f"Сегодня (UTC): ${_money(snap.get('day_pnl'))}",
            f"7 дней: ${_money(snap.get('pnl_7d'))}",
            f"За всё время: ${_money(snap.get('pnl_all'))}",
            f"Комиссия тейкера: ${_money(snap.get('fees_paid')).lstrip('+')}",
            f"Ребейт мейкера: ${_money(snap.get('maker_rebates'))}",
            f"Ребейт тейкера: ${_money(snap.get('taker_rebates'))}",
            f"Награды ликвидности: ${_money(snap.get('liquidity_rewards'))}",
            f"Газ: ${_money(snap.get('gas_paid')).lstrip('+')}",
            "",
            "Отдача на оборот (наши закрытые окна / оборот)",
        ]
        for key, title in (("d7", "7 дней"), ("d14", "14 дней"), ("d30", "30 дней")):
            row = edge.get(key) or {}
            roi = row.get("roi_pct")
            lines.append(f"· {title}: {('—' if roi is None else str(roi) + '%')} на ${row.get('notional', 0)}")
        lines += [
            "",
            f"Закрытых окон: {stats.get('markets', 0)}",
            f"Плюс: {stats.get('wins', 0)} · минус: {stats.get('losses', 0)}",
            f"Доля плюсовых: {stats.get('win_rate_pct', 0)}%",
            f"MERGE (справочно; часть уже входит в закрытые окна): {stats.get('merges', 0)} на ${_money(stats.get('merge_pnl', 0))}",
        ]
        if coverage.get("positions"):
            lines.append(
                "Оценка позиций: "
                f"свежий бид {coverage.get('fresh', 0)} · "
                f"сохранённый бид {coverage.get('cached', 0)} · "
                f"по цене входа {coverage.get('entry_fallback', 0)}"
            )
            if coverage.get("entry_fallback", 0):
                lines.append("ВНИМАНИЕ: для части позиций нет бида; капитал по ним оценён по цене входа.")
        lines.append("Доходность на оборот — PnL закрытых окон / оборот, не доходность всего капитала.")
        return "\n".join(lines)

    def _positions(self) -> str:
        snap = self.engine.snapshot()
        rows = snap.get("positions") or []
        if not rows:
            return "Открытых позиций нет."
        lines = [f"Открытые позиции (показаны {min(12, len(rows))} из {len(rows)}; оценка по биду/кэшу)"]
        for row in rows[:12]:
            lines.append(
                f"{row['asset']} {row['timeframe']} {row['outcome']}: "
                f"{row['shares']} шт, вход {row['avg_price']}, сейчас {row['mark']}, "
                f"результат {_money(row['unrealized'])}"
            )
        return "\n".join(lines)

    def _fills(self) -> str:
        snap = self.engine.snapshot()
        fills = snap.get("fills") or []
        if not fills:
            return "Сделок пока нет."
        lines = ["Последние сделки"]
        for fill in fills[:10]:
            lines.append(
                f"{fill.get('outcome')} {fill.get('asset')} {fill.get('shares')} @ {fill.get('price')} "
                f"комиссия {fill.get('fee')}"
            )
        return "\n".join(lines)

    def _markets(self) -> str:
        snap = self.engine.snapshot()
        rows = snap.get("breakdown") or []
        if not rows:
            return "По рынкам ещё нет закрытых окон."
        lines = ["Результат по рынкам"]
        for row in rows:
            lines.append(f"{row['bucket']}: окон {row['markets']}, плюс {row['wins']}, итог ${row['pnl']}")
        return "\n".join(lines)

    def _strategy(self) -> str:
        snap = self.engine.snapshot()
        limits = snap.get("limits") or {}
        lines = [snap.get("strategy_title") or "Стратегия"]
        lines.extend(snap.get("strategy_lines") or [])
        lines.extend([
            "",
            f"Размер заявки: ${limits.get('order_clip_usd')}",
            f"Лимит на окно: ${limits.get('max_window_risk_usd')}",
            f"Лимит на все окна: ${limits.get('max_total_exposure_usd')}",
            f"Стоп за день: −${limits.get('max_daily_loss_usd')}",
            f"Комиссии сейчас: {self.engine.snapshot().get('fee_regime')}",
        ])
        return "\n".join(lines)

    def _errors(self) -> str:
        rows = self.engine.snapshot().get("errors") or []
        if not rows:
            return "Ошибок нет."
        return "Последние ошибки\n" + "\n".join(rows[-8:])

    def _help(self) -> str:
        return "\n".join([
            "Кнопки",
            "Обзор — капитал и состояние",
            "Прибыль — сегодня, 7 дней, всё время, доля плюсовых окон",
            "Позиции — что куплено и текущая оценка",
            "Сделки — последние исполнения",
            "Рынки — итог по активу и длине окна",
            "Стратегия — правила и лимиты",
            "Кошельки — добавить адрес, переключиться и вернуться к истории каждого кошелька",
            "ADAPTIVE — размер рассчитывается по нашему капиталу и полному балансу кошелька (позиции + свободный pUSD); 30% оставляется в резерве. Если RPC не даёт свежий баланс, новые копии приостанавливаются.",
            "EXACT — строгое копирование количества акций 1:1; если не хватает средств, сделка пропускается",
            "Пауза — не ставить новые заявки",
            "Стоп — снять заявки и слить пары в доллары",
            "",
            "Команды: /status /pnl /positions /fills /wallets /addwallet 0x… /pause /resume /kill",
        ])

    async def _handle(self, action: str) -> tuple[str, dict]:
        key = (action or "").strip()
        lowered = key.lower()
        if self._awaiting_wallet and not lowered.startswith("/"):
            self._awaiting_wallet = False
            try:
                result = await self.engine.switch_copy_wallet(key)
                active = self.engine.cfg.copy_wallet
                return (
                    ("Кошелёк уже активен: " if not result.get("changed") else "Кошелёк переключён: ")
                    + active + "\nИстория и PAPER-баланс этого кошелька отдельные."
                    + ("" if self.engine._copy_positions_ready else "\nБОТ НА ПАУЗЕ: не удалось безопасно импортировать открытые позиции; проверь ошибки и повтори запуск."),
                    _kb_main(),
                )
            except Exception as exc:
                return f"Не удалось подключить кошелёк: {exc}", _kb_main()
        key = lowered
        if key.startswith("/addwallet "):
            address = key.split(None, 1)[1].strip()
            try:
                result = await self.engine.switch_copy_wallet(address)
                reply = "Кошелёк активен: " + self.engine.cfg.copy_wallet + "\nДля него используется отдельная история PAPER."
                if not self.engine._copy_positions_ready:
                    reply += "\nБОТ НА ПАУЗЕ: не удалось безопасно импортировать открытые позиции; проверь ошибки и повтори запуск."
                return reply, _kb_main()
            except Exception as exc:
                return f"Не удалось подключить кошелёк: {exc}", _kb_main()
        if key in ("/start", "start", "help", "/help"):
            return self._help(), _kb_main()
        if key in ("status", "/status"):
            return self._status(), _kb_main()
        if key in ("pnl", "/pnl"):
            return self._pnl(), _kb_main()
        if key in ("positions", "/positions"):
            return self._positions(), _kb_main()
        if key in ("fills", "/fills", "markets"):
            return (self._markets() if key == "markets" else self._fills()), _kb_main()
        if key == "strategy":
            return self._strategy(), _kb_main()
        if key == "errors":
            return self._errors(), _kb_main()
        if key in ("wallets", "/wallets"):
            profiles = self.engine.list_copy_wallets()
            active = self.engine.cfg.copy_wallet.lower()
            lines = ["Подключённые кошельки", "Активный: " + active, ""]
            shared = (profiles[0].get("history") or {}) if profiles else {}
            if shared:
                account_line = (
                    "Общий PAPER-счёт: старт " + _money(shared.get("initial"))
                    + " · свободно " + _money(shared.get("cash"))
                    + " · реализ. PnL " + _money(shared.get("realized"))
                )
                if shared.get("total_pnl") is not None:
                    account_line += " · общий PnL " + _money(shared.get("total_pnl"))
                lines.append(account_line)
                lines.append(
                    "Баланс и позиции общие; исполнения ниже относятся к каждому источнику отдельно."
                )
                lines.append("")
            for profile in profiles:
                address = str(profile.get("address") or "")
                marker = "● " if address.lower() == active else "○ "
                history = profile.get("history") or {}
                lines.append(
                    marker + address
                    + " · " + str(profile.get("size_mode", "adaptive")).upper()
                    + " · исполнений " + str(history.get("fills", 0))
                )
            lines.append("\nВыбери кошелёк ниже или добавь новый адрес.")
            return "\n".join(lines), _kb_wallets(profiles, active)
        if key == "wallet_add":
            self._awaiting_wallet = True
            return "Отправь публичный адрес Polymarket-кошелька (0x + 40 символов). Приватный ключ или seed-фразу НЕ отправляй.", _kb_main()
        if key.startswith("wallet:"):
            address = key.split(":", 1)[1]
            try:
                result = await self.engine.switch_copy_wallet(address)
                reply = "Активный кошелёк: " + self.engine.cfg.copy_wallet + "\nИстория копирования и атрибуция отдельные; PAPER-баланс и позиции общие для всех кошельков."
                if not self.engine._copy_positions_ready:
                    reply += "\nБОТ НА ПАУЗЕ: не удалось безопасно импортировать открытые позиции; проверь ошибки и повтори запуск."
                return reply, _kb_main()
            except Exception as exc:
                return f"Не удалось переключить кошелёк: {exc}", _kb_main()
        if key in ("mode_adaptive", "/mode_adaptive"):
            open_positions = self.engine.set_copy_size_mode("adaptive")
            reply = "Включён ADAPTIVE: размер рассчитывается пропорционально капиталу; 30% капитала защищены резервом."
            if open_positions:
                reply += "\nВнимание: уже открытые позиции сохраняют прежний размер; при переключении режима последующие SELL могут не совпасть с объёмом старого входа."
            return reply, _kb_main()
        if key in ("mode_exact", "/mode_exact"):
            open_positions = self.engine.set_copy_size_mode("exact")
            reply = "Включён EXACT: копируется исходное количество акций 1:1. Если не хватает денег, ликвидности или инвентаря — сделка пропускается."
            if open_positions:
                reply += "\nВнимание: уже открытые позиции сохраняют прежний размер; SELL может быть пропущен, если точное количество акций не совпадает с имеющимся PAPER-инвентарём."
            return reply, _kb_main()
        if key in ("resume", "/resume"):
            self.engine.resume()
            return "Торговля включена.", _kb_main()
        if key in ("pause", "/pause"):
            self.engine.pause()
            return "Пауза. Уже открытое остаётся.", _kb_main()
        if key in ("kill", "/kill"):
            return "Снять заявки и слить пары?", _kb_kill()
        if key == "kill_confirm":
            result = await self.engine.emergency_kill()
            return f"Стоп. Результат merge: ${result.get('merged_pnl', 0):.2f}", _kb_main()
        return self._status(), _kb_main()

    async def _poll(self) -> None:
        assert self._session
        while self._running:
            try:
                params = {"offset": self._offset, "timeout": 25, "allowed_updates": ["message", "callback_query"]}
                async with self._session.get(f"{self._base}/getUpdates", params=params) as response:
                    if response.status != 200:
                        await asyncio.sleep(3)
                        continue
                    data = await response.json(content_type=None)
                for update in data.get("result", []):
                    self._offset = max(self._offset, update["update_id"] + 1)
                    if "message" in update:
                        message = update["message"]
                        if str((message.get("chat") or {}).get("id", "")).strip() != self.chat_id:
                            continue
                        text = (message.get("text") or "").strip()
                        if text:
                            reply, keyboard = await self._handle(text)
                            await self.send(reply, keyboard=keyboard)
                    elif "callback_query" in update:
                        query = update["callback_query"]
                        chat_id = str(((query.get("message") or {}).get("chat") or {}).get("id", "")).strip()
                        await self._answer(query.get("id", ""))
                        if chat_id != self.chat_id:
                            continue
                        reply, keyboard = await self._handle(query.get("data") or "status")
                        await self.send(reply, keyboard=keyboard)
            except asyncio.CancelledError:
                break
            except Exception as exc:  # noqa: BLE001
                log.warning("poll: %s", exc)
                await asyncio.sleep(4)
