"""Telegram control: transport, routing and confirmation flows.

Screens live in ``tg_views`` (pure functions). This module only moves
messages, keeps the small conversation state (what input we are waiting
for) and makes sure nothing important changes without a confirmation:
switching the copied wallet, the size mode, numeric settings and virtual
capital all require an explicit ✅ press.
"""

from __future__ import annotations

import asyncio
import logging
import re
import secrets
import time
from decimal import Decimal, InvalidOperation
from typing import Any

import aiohttp

from . import tg_views as v
from .config import ASSETS
from .copy_wallet import is_valid_wallet_address
from .mode_switch import ModeSwitch
from .engine import TradingEngine

log = logging.getLogger("polybot.telegram")

HISTORY_PAGE = 8
PERIOD_SECONDS = {"d": 86400, "w": 7 * 86400, "a": None}
_TAG = re.compile(r"<[^>]+>")

# Callback ids sent by keyboards of the previous bot version. Old messages
# stay in the chat, so their buttons must still lead somewhere sensible.
LEGACY = {
    "status": "bot", "pnl": "pf", "positions": "pos:0", "fills": "h:all:d:0",
    "markets": "st", "strategy": "set", "errors": "hl", "wallets": "w",
    "wallet_add": "wadd", "kill": "pause", "kill_confirm": "pause",
    "mode_adaptive": "smy:adaptive", "mode_exact": "smy:exact",
}


class TelegramController:
    def __init__(self, engine: TradingEngine, maker: TradingEngine | None = None,
                 live: TradingEngine | None = None, switch: ModeSwitch | None = None) -> None:
        self.engine = engine
        self.maker = maker
        self.live = live
        # One switch between paper and real money (see mode_switch.py).
        self.switch = switch or ModeSwitch([engine, maker], live)
        self.token = (engine.cfg.telegram_bot_token or "").strip()
        self.chat_id = str(engine.cfg.telegram_chat_id or "").strip()
        self.enabled = bool(self.token and self.chat_id)
        self._task: asyncio.Task | None = None
        self._running = False
        self._offset = 0
        self._session: aiohttp.ClientSession | None = None
        self._out: asyncio.Queue = asyncio.Queue()
        self._send_task: asyncio.Task | None = None
        self._restart_task: asyncio.Task | None = None
        # What the next plain text message means: {"kind": ..., "key": ..., "at": ts}
        self._awaiting: dict[str, Any] | None = None
        # Confirmation tokens: token -> {"action": ..., "value": ..., "expires": ts}
        self._pending: dict[str, dict[str, Any]] = {}
        # The open-bets screen keeps itself fresh: {"data", "message_id", "until", "body", "sent"}.
        self._auto: dict[str, Any] | None = None
        self._auto_task: asyncio.Task | None = None
        # Pop-up text for the button just pressed (a refusal must be seen).
        self._alert = ""

    # Backwards-compatible flag used by older tests/tools.
    @property
    def _awaiting_wallet(self) -> bool:
        return bool(self._awaiting and self._awaiting.get("kind", "").startswith("wallet"))

    @property
    def _maker_mode(self) -> bool:
        return self.engine.cfg.strategy == "maker_ladder"

    @property
    def _base(self) -> str:
        return f"https://api.telegram.org/bot{self.token}"

    # ---- lifecycle and transport ----------------------------------------

    async def start(self) -> None:
        if not self.enabled:
            return
        self._running = True
        self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=40), trust_env=True)
        self.engine.set_notifier(self.notify)
        if self.live is not None:
            self.live.set_notifier(self.notify_live)
        self.switch.notify = self.notify_switch
        self._send_task = asyncio.create_task(self._sender(), name="telegram_send")
        self._task = asyncio.create_task(self._poll(), name="telegram")
        self._auto_task = asyncio.create_task(self._auto_refresh(), name="telegram_auto")
        await self._set_menu_button()
        text, keyboard = self._main()
        await self.send("Бот запущен.\n\n" + text, keyboard=keyboard)
        if self.live is not None:
            self._restart_task = asyncio.create_task(self._live_restart_notice(), name="telegram_live_notice")

    async def _live_restart_notice(self, timeout: float = 180.0) -> None:
        """After a restart the real account is always stopped. If it was trading
        before, say so with a one-tap way back (still behind a confirmation)."""
        live = self.live
        deadline = time.time() + timeout
        while self._running and live is not None and time.time() < deadline:
            view = live.live_view()
            if view.get("connected") or view.get("error"):
                break
            await asyncio.sleep(2)
        if not self._running or live is None or not getattr(live, "live_was_on", False):
            return
        text, keyboard = v.live_restart_notice(live.live_view())
        await self.send(text, keyboard=keyboard)

    async def stop(self) -> None:
        self._running = False
        tasks = (self._task, self._send_task, self._restart_task, getattr(self, "_auto_task", None))
        for task in tasks:
            if task:
                task.cancel()
        for task in tasks:
            if not task:
                continue
            try:
                await task
            except asyncio.CancelledError:
                pass
        if self._session:
            await self._session.close()
            self._session = None

    async def send(self, text: str, keyboard: dict | None = None, *, edit_id: int | None = None,
                   html: bool = True) -> None:
        if not self.enabled:
            return
        await self._out.put(((text or "")[:4000], keyboard, edit_id, html))

    async def notify(self, text: str) -> None:
        # Engine notes are plain text (no keyboard: that was the 429 spam).
        if self.switch.real_active:
            # Real money is on: only the real account talks to the chat.
            return
        await self.send(text, keyboard=None, html=False)

    async def notify_switch(self, text: str) -> None:
        await self.send("💵 " + (text or ""), keyboard=None, html=False)

    async def notify_live(self, text: str) -> None:
        await self.send("💵 РЕАЛ · " + (text or ""), keyboard=None, html=False)

    async def _post(self, method: str, payload: dict) -> tuple[int, str, dict]:
        assert self._session is not None
        async with self._session.post(f"{self._base}/{method}", json=payload) as response:
            body = await response.text()
            return response.status, body, dict(response.headers)

    async def _deliver(self, text: str, keyboard: dict | None, edit_id: int | None, html: bool) -> None:
        payload: dict[str, Any] = {"chat_id": self.chat_id, "text": text, "disable_web_page_preview": True}
        if html:
            payload["parse_mode"] = "HTML"
        if keyboard:
            payload["reply_markup"] = keyboard
        method = "sendMessage"
        if edit_id:
            method = "editMessageText"
            payload["message_id"] = edit_id
        delay = 1.2
        for attempt in range(4):
            if not self._session:
                return
            try:
                status, body, headers = await self._post(method, payload)
            except Exception as exc:  # noqa: BLE001
                log.warning("telegram send: %s", exc)
                await asyncio.sleep(delay)
                delay *= 2
                continue
            if status == 200:
                return
            if status == 429:
                try:
                    wait = float(headers.get("Retry-After") or 5)
                except ValueError:
                    wait = 5.0
                await asyncio.sleep(wait)
                continue
            if status == 400:
                if "message is not modified" in body:
                    return
                if method == "editMessageText":
                    # Message too old or deleted: send a fresh one instead.
                    method = "sendMessage"
                    payload.pop("message_id", None)
                    continue
                if "parse" in body.lower() and payload.get("parse_mode"):
                    payload.pop("parse_mode", None)
                    payload["text"] = _TAG.sub("", text)
                    continue
            if status in (500, 502, 503, 504) and attempt < 3:
                await asyncio.sleep(delay)
                delay *= 2
                continue
            log.warning("telegram %s %s", status, body[:180])
            return

    async def _sender(self) -> None:
        """One message at a time; 429/5xx back off instead of crashing."""
        while self._running:
            try:
                text, keyboard, edit_id, html = await asyncio.wait_for(self._out.get(), timeout=1.0)
            except asyncio.TimeoutError:
                continue
            except asyncio.CancelledError:
                break
            await self._deliver(text, keyboard, edit_id, html)
            await asyncio.sleep(0.35)

    async def _answer(self, callback_id: str, text: str = "", alert: bool = False) -> None:
        if not self._session or not callback_id:
            return
        try:
            payload = {"callback_query_id": callback_id}
            if text:
                payload["text"] = text[:200]
            if alert:
                payload["show_alert"] = True
            await self._post("answerCallbackQuery", payload)
        except Exception:  # noqa: BLE001
            pass

    async def _poll(self) -> None:
        assert self._session
        while self._running:
            try:
                params = {"offset": self._offset, "timeout": 25,
                          "allowed_updates": '["message","callback_query"]'}
                async with self._session.get(f"{self._base}/getUpdates", params=params) as response:
                    if response.status != 200:
                        await asyncio.sleep(3)
                        continue
                    data = await response.json(content_type=None)
                for update in data.get("result", []):
                    self._offset = max(self._offset, update["update_id"] + 1)
                    await self._dispatch(update)
            except asyncio.CancelledError:
                break
            except Exception as exc:  # noqa: BLE001
                log.warning("poll: %s", exc)
                await asyncio.sleep(4)

    async def _dispatch(self, update: dict) -> None:
        if "message" in update:
            message = update["message"]
            if str((message.get("chat") or {}).get("id", "")).strip() != self.chat_id:
                return
            text = (message.get("text") or "").strip()
            if text:
                reply, keyboard = await self.handle(text)
                await self.send(reply, keyboard=keyboard)
        elif "callback_query" in update:
            query = update["callback_query"]
            message = query.get("message") or {}
            chat_id = str((message.get("chat") or {}).get("id", "")).strip()
            if chat_id != self.chat_id:
                await self._answer(query.get("id", ""))
                return
            data = query.get("data") or "m"
            self._alert = ""
            reply, keyboard = await self.handle(data, callback=True)
            message_id = message.get("message_id")
            auto = self._auto_screen(data)
            if auto:
                self._auto = {"data": data, "message_id": message_id, "until": time.time() + self.AUTO_FOR_S,
                              "body": reply, "sent": time.time()}
            elif self._auto and self._auto.get("message_id") == message_id:
                self._auto = None
            alert = getattr(self, "_alert", "")
            # A refusal pops up over the chat so it cannot be missed.
            await self._answer(query.get("id", ""), alert or "Обновлено", alert=bool(alert))
            await self.send(self._stamp(reply, auto=auto), keyboard=keyboard, edit_id=message_id)

    # ---- self-refreshing open-bets screen ---------------------------------

    AUTO_EVERY_S = 5.0
    AUTO_FOR_S = 600.0

    @staticmethod
    def _auto_screen(data: str) -> bool:
        parts = str(data or "").split(":")
        if parts and parts[0] == "lv":
            parts = parts[1:]
        return bool(parts) and parts[0] == "pos"

    def _stamp(self, reply: str, *, auto: bool = False) -> str:
        # A visible time stamp: a refresh always changes the message, so
        # Telegram never answers "not modified" and the screen visibly
        # updates even when the numbers did not move.
        clock = time.strftime('%H:%M:%S', time.gmtime())
        if auto:
            return f"{reply}\n\n🕒 {clock} UTC · обновляется само каждые {self.AUTO_EVERY_S:g} с (10 минут)"
        return f"{reply}\n\n🕒 обновлено {clock} UTC"

    async def _auto_refresh_once(self) -> None:
        auto = self._auto
        if not auto:
            return
        now = time.time()
        if now >= auto["until"]:
            self._auto = None
            return
        reply, keyboard = await self.handle(auto["data"], callback=True)
        if self._auto is not auto:
            return          # the owner pressed another button meanwhile
        if reply == auto["body"] and now - auto["sent"] < 30:
            return          # nothing moved: do not spend Telegram edits
        auto["body"], auto["sent"] = reply, now
        await self.send(self._stamp(reply, auto=True), keyboard=keyboard, edit_id=auto["message_id"])

    async def _auto_refresh(self) -> None:
        while self._running:
            try:
                await asyncio.sleep(self.AUTO_EVERY_S)
                await self._auto_refresh_once()
            except asyncio.CancelledError:
                break
            except Exception as exc:  # noqa: BLE001
                log.warning("auto refresh: %s", exc)

    # ---- routing -------------------------------------------------------------

    async def _handle(self, action: str) -> tuple[str, dict]:
        """Compatibility entry point (tests, old callers)."""
        return await self.handle(action, callback=not str(action).startswith(("/", "0x")))

    async def handle(self, action: str, *, callback: bool = False) -> tuple[str, dict]:
        raw = (action or "").strip()
        try:
            if callback:
                return await self._callback(LEGACY.get(raw, raw))
            return await self._text(raw)
        except Exception as exc:  # noqa: BLE001
            log.exception("telegram handler failed for %r", raw[:40])
            return f"⚠️ Не удалось выполнить действие: {v.esc(exc)}", v.kb(v.BACK)

    async def _text(self, text: str) -> tuple[str, dict]:
        lowered = text.lower()
        if lowered.startswith("/"):
            self._awaiting = None
            command, _, arg = lowered.partition(" ")
            if command == "/addwallet":
                if self._maker_mode:
                    return self._main()
                return await self._probe(arg.strip(), offer_switch=True)
            mapped = {
                "/start": "m", "/menu": "m", "/status": "bot", "/portfolio": "pf", "/pnl": "pf",
                "/positions": "pos:0", "/history": "h:all:d:0", "/fills": "h:all:d:0",
                "/stats": "st", "/wallet": "w", "/wallets": "w", "/settings": "set",
                "/health": "hl", "/help": "help", "/pause": "pause", "/resume": "resume",
            }.get(command)
            if mapped:
                return await self._callback(mapped)
            return v.maker_help_menu() if self._maker_mode else v.help_menu()
        awaiting = self._awaiting
        if awaiting and time.time() - float(awaiting.get("at", 0)) > 300:
            self._awaiting = awaiting = None
        if awaiting is None:
            if self._maker_mode:
                return self._main()
            if is_valid_wallet_address(text):
                # A pasted address alone never switches anything: check and ask.
                return await self._probe(text, offer_switch=True)
            return self._main()
        self._awaiting = None
        kind = awaiting.get("kind")
        if kind in ("wallet_switch", "wallet_check"):
            return await self._probe(text, offer_switch=kind == "wallet_switch")
        if kind == "setting":
            if awaiting.get("target") == "live":
                if self.live is None:
                    return self._main()
                return self._as_live(self._confirm_setting, awaiting["key"], text)
            return self._confirm_setting(awaiting["key"], text)
        return self._main()

    async def _callback(self, data: str) -> tuple[str, dict]:
        if not data.startswith("ok:"):
            self._awaiting = None
        head, _, rest = data.partition(":")
        engine = self.engine
        if head == "m":
            return self._main()
        if head == "pf" or (head == "st" and self._maker_mode):
            if self._maker_mode:
                twin = self.maker.statistics() if self.maker is not None and engine is not self.live else None
                return v.maker_portfolio(engine.statistics(), engine.capital_view(), twin)
            return v.portfolio(engine.statistics(), engine.capital_view())
        if head == "buy" and self._maker_mode:
            return v.buys(engine.buys_view())
        if head == "bot":
            if self._maker_mode:
                return v.maker_status(engine.health(), engine.maker_view())
            return v.bot_status(engine.health(), self._bot_info())
        if head == "strat":
            from .engine import _strategy_lines

            report = engine.ledger.model_edge_report(engine.mode) if self._maker_mode else None
            return v.strategy(_strategy_lines(engine.cfg), report)
        if head == "tf":
            from .config import TIMEFRAMES

            if (self._maker_mode and getattr(engine.cfg, "maker_fair", True) and rest != "5m"
                    and rest not in engine.cfg.enabled_timeframes):
                # Turning an unsupported window off is fine; turning one on is not.
                text, keyboard = self._settings_screen()
                return ("ℹ️ Модель цены проверена только на 5-минутных рынках BTC. "
                        "Другие окна включить нельзя.\n\n" + text), keyboard
            frames = list(engine.cfg.enabled_timeframes)
            if rest in frames:
                if len(frames) > 1:
                    frames.remove(rest)
            elif rest in TIMEFRAMES:
                frames.append(rest)
            engine.update_setting("enabled_timeframes", [t for t in TIMEFRAMES if t in frames])
            return self._settings_screen()
        if head == "lv":
            if rest == "accept" and self.live is not None:
                token = self._remember({"action": "live_accept"})
                view = self.live.live_view()
                return v.confirm(
                    "⚠️ <b>Принять баланс биржи как верный?</b>\n\n"
                    f"{v.esc(view.get('error') or '')}\n"
                    f"На бирже сейчас: {v.usd(view.get('balance'))}.\n"
                    "Разница будет записана как вывод/пополнение (не как прибыль или убыток). "
                    "Делайте это, только если вы сами выводили или переводили деньги.", token, back="lv")
            return self._live_route(rest)
        if (head == "ok" and self._pending.get(rest, {}).get("action") == "live_accept"
                and self._pending[rest]["expires"] > time.time()):
            self._pending.pop(rest, None)
            if self.live is not None:
                await self.live.live_accept_balance()
            text, keyboard = self._live_screen("")
            return "✅ Баланс биржи принят.\n\n" + text, keyboard
        if self._maker_mode and head in ("cmp", "mk", "tw") and self.maker is not None:
            if head == "mk" and rest == "pause":
                self.maker.pause()
            elif head == "mk" and rest == "resume":
                self.maker.resume()
            if head in ("tw", "mk"):
                return v.maker_portfolio(self.maker.statistics(), self.maker.capital_view(),
                                         title="🛡 Осторожный счёт", cautious=True,
                                         paused=self.maker.health().get("status") == "paused")
            return v.twin_compare(
                engine.statistics(), engine.health(),
                self.maker.statistics(), self.maker.health(),
                engine.ledger.model_edge_report(engine.mode),
                self.maker.ledger.model_edge_report(self.maker.mode),
            )
        if self._maker_mode and head in ("w", "wadd", "wchk", "wsw", "sm", "smy", "sa", "sat", "adv", "cmp"):
            text, keyboard = self._main()
            return "ℹ️ В мейкер-стратегии кошелёк не копируется — этот раздел не используется.\n\n" + text, keyboard
        if head == "pos":
            return v.positions(engine.positions_view(), _int(rest))
        if head == "pd":
            rows = engine.positions_view()
            index = _int(rest)
            return v.position_detail(rows[index] if 0 <= index < len(rows) else None, index)
        if head == "h":
            kind, period, page = (rest.split(":") + ["all", "d", "0"])[:3]
            return self._history(kind, period, _int(page))
        if head == "st":
            return v.statistics(engine.statistics())
        if head == "w":
            return v.wallet(self._wallet_info())
        if head == "wadd":
            self._awaiting = {"kind": "wallet_switch", "at": time.time()}
            return ("✏️ Отправьте публичный адрес Polymarket-кошелька (0x + 40 символов).\n"
                    "Перед переключением бот покажет проверку и попросит подтверждение.\n"
                    "Никогда не отправляйте приватный ключ или seed-фразу.", v.kb([v.btn("Отмена", "w")]))
        if head == "wchk":
            self._awaiting = {"kind": "wallet_check", "at": time.time()}
            return "🔍 Отправьте адрес, который нужно проверить. Ничего не будет переключено.", v.kb([v.btn("Отмена", "w")])
        if head == "wsw":
            return await self._switch_wallet(rest)
        if head == "set":
            return self._settings_screen()
        if head == "adv":
            return v.advice(engine.balance_advice())
        if head == "sm":
            return v.size_modes(engine.cfg.copy_size_mode)
        if head == "smy":
            mode = rest.strip().lower()
            token = self._remember({"action": "size_mode", "value": mode})
            text = (f"Переключить размер сделок на <b>{v.MODE_NAME.get(mode, v.esc(mode))}</b>?\n"
                    "Уже открытые позиции не изменятся.")
            return v.confirm(text, token, back="sm")
        if head == "si":
            return self._prompt_setting(rest)
        if head == "tg":
            current = bool(getattr(engine.cfg, rest, False))
            engine.update_setting(rest, not current)
            return self._settings_screen()
        if head == "sa":
            return v.assets(engine.cfg.enabled_assets, list(ASSETS))
        if head == "sat":
            selected = list(engine.cfg.enabled_assets)
            asset = rest.upper()
            if asset in selected:
                if len(selected) == 1:
                    text, keyboard = v.assets(selected, list(ASSETS))
                    return "⚠️ Нужен хотя бы один актив.\n\n" + text, keyboard
                selected.remove(asset)
            elif asset in ASSETS:
                selected.append(asset)
            engine.update_setting("enabled_assets", selected)
            return v.assets(engine.cfg.enabled_assets, list(ASSETS))
        if head == "ok":
            return self._apply(rest)
        if head == "hl":
            check = engine.verify_accounting()
            return v.health(engine.health(), check, self._latency())
        if head == "cmp":
            return self._compare()
        if head == "mk":
            if self.maker is not None:
                if rest == "pause":
                    self.maker.pause()
                elif rest == "resume":
                    self.maker.resume()
            return self._compare()
        if head == "help":
            return v.maker_help_menu() if self._maker_mode else v.help_menu()
        if head == "hp":
            return v.maker_help_topic(rest) if self._maker_mode else v.help_topic(rest)
        if head == "pause":
            engine.pause()
            return self._status_screen()
        if head == "resume":
            engine.resume()
            text, keyboard = self._status_screen()
            if engine.paused:
                problem = engine.errors[-1].split("|", 1)[-1].strip() if engine.errors else "проверьте «Здоровье системы»"
                text = f"⚠️ Запуск отклонён: {v.esc(problem)}\n\n" + text
            return text, keyboard
        return self._main()

    # ---- screens with data ---------------------------------------------------

    def _app_url(self) -> str:
        from .tg_webapp import app_url
        return app_url(getattr(self.engine.cfg, "public_url", ""), "")

    def _with_app(self, screen: tuple[str, dict]) -> tuple[str, dict]:
        """Main menu: the live app (Telegram Mini App) opens from the top row."""
        text, keyboard = screen
        url = self._app_url()
        if not url:
            return text, keyboard
        rows = list((keyboard or {}).get("inline_keyboard", []))
        rows.insert(0, [{"text": "📊 Открыть приложение", "web_app": {"url": url}}])
        return text, {**(keyboard or {}), "inline_keyboard": rows}

    async def _set_menu_button(self) -> None:
        """The blue button next to the message field opens the live app."""
        url = self._app_url()
        if not url:
            return
        try:
            status, body, _ = await self._post("setChatMenuButton", {
                "chat_id": int(str(self.chat_id).strip()),
                "menu_button": {"type": "web_app", "text": "📊 Приложение", "web_app": {"url": url}},
            })
            if status != 200:
                log.warning("telegram menu button %s %s", status, body[:180])
        except Exception as exc:  # noqa: BLE001
            log.warning("telegram menu button: %s", exc)

    def _main(self) -> tuple[str, dict]:
        return self._with_app(self._main_screen())

    def _main_screen(self) -> tuple[str, dict]:
        if self._maker_mode and self.live is not None and self.switch.real_active:
            return v.live_main_menu(self.live.live_view(), self.live.statistics(), self.switch.state(),
                                    twin=self.maker.statistics() if self.maker is not None else None,
                                    paper=self.engine.statistics())
        if self._maker_mode:
            return v.maker_main_menu(self.engine.health(), self.engine.statistics(),
                                     twin=self.maker.statistics() if self.maker is not None else None,
                                     live=self.live.live_view() if self.live is not None else None)
        return v.main_menu(self.engine.health(), self.engine.statistics())

    def _status_screen(self) -> tuple[str, dict]:
        if self._maker_mode:
            return v.maker_status(self.engine.health(), self.engine.maker_view())
        return v.bot_status(self.engine.health(), self._bot_info())

    def _settings_screen(self) -> tuple[str, dict]:
        from .config import TIMEFRAMES

        if self._maker_mode:
            frames = ["5m"] if getattr(self.engine.cfg, "maker_fair", True) else list(TIMEFRAMES)
            cfg = self.engine.cfg
            return v.maker_settings({**self.engine.settings(), "auto_limits": self.engine._limits_auto(),
                                     "rung_shares": cfg.rung_shares, "maker_min_edge": cfg.maker_min_edge}, frames)
        return v.settings(self.engine.settings(), list(ASSETS))

    def _compare(self) -> tuple[str, dict]:
        maker = self.maker
        return v.compare(
            self.engine.statistics(), self.engine.health(),
            maker.statistics() if maker is not None else None,
            maker.health() if maker is not None else None,
        )

    def _latency(self) -> dict:
        return {
            name: {"p50": self.engine._latency_percentile(name, 0.50),
                   "p95": self.engine._latency_percentile(name, 0.95)}
            for name in ("detection", "decision", "execution", "total", "commit_ms")
        }

    def _bot_info(self) -> dict:
        engine = self.engine
        return {
            "wallet": engine.cfg.copy_wallet.lower(),
            "assets": list(engine.cfg.enabled_assets),
            "size_mode": engine.cfg.copy_size_mode,
            "last_event_at": engine._copy_last_seen_at or None,
            "fates": engine.ledger.event_fates(engine.mode),
            "latency": self._latency(),
        }

    def _history(self, kind: str, period: str, page: int) -> tuple[str, dict]:
        seconds = PERIOD_SECONDS.get(period, 86400)
        since = time.time() - seconds if seconds else None
        if self._maker_mode:
            kind = kind if kind in ("all", "fill", "merge", "result") else "all"
            rows, total = self.engine.ledger.activity_feed(
                self.engine.mode, kind=kind, since=since, limit=HISTORY_PAGE, offset=page * HISTORY_PAGE,
            )
            return v.maker_history(rows, total, kind, period, page, HISTORY_PAGE)
        rows, total = self.engine.ledger.copies_filtered(
            self.engine.mode, kind=kind, since=since, limit=HISTORY_PAGE, offset=page * HISTORY_PAGE,
        )
        return v.history(rows, total, kind, period, page, HISTORY_PAGE)

    def _wallet_info(self) -> dict:
        engine = self.engine
        counts = engine.ledger.wallet_copy_counts(engine.mode)
        profiles = []
        for profile in engine.list_copy_wallets():
            address = str(profile.get("address") or "").lower()
            profiles.append({**profile, "address": address, "counts": counts.get(address, {})})
        return {"active": engine.cfg.copy_wallet.lower(), "profiles": profiles}

    async def _probe(self, address: str, *, offer_switch: bool) -> tuple[str, dict]:
        address = address.strip()
        if offer_switch and address.lower() == self.engine.cfg.copy_wallet.lower():
            return "Этот кошелёк уже копируется.", v.kb([v.btn("🎯 Кошелёк", "w")], v.BACK)
        result = await self.engine.probe_wallet(address)
        return v.wallet_probe(result, offer_switch=offer_switch and bool(result.get("valid")))

    async def _switch_wallet(self, address: str) -> tuple[str, dict]:
        if not is_valid_wallet_address(address):
            return "❌ Неверный адрес.", v.kb(v.BACK)
        result = await self.engine.switch_copy_wallet(address)
        text = ("✅ Теперь копируется кошелёк\n<code>" + self.engine.cfg.copy_wallet + "</code>"
                if result.get("changed") else "Этот кошелёк уже копируется.")
        text += "\nБаланс и позиции общие; история ведётся отдельно по каждому кошельку."
        if not self.engine._copy_positions_ready:
            text += "\n⏸ Бот на паузе: не удалось безопасно импортировать открытые позиции. Подробности — в «Здоровье системы»."
        return text, v.kb([v.btn("🎯 Кошелёк", "w")], v.BACK)

    # ---- settings with confirmation ----------------------------------------

    def _capital_twin(self):
        """The cautious paper account that gets the same paper money, if any."""
        if self._maker_mode and self.maker is not None and self.engine is not self.live:
            return self.maker
        return None

    def _current_text(self, key: str) -> str:
        cfg = self.engine.cfg
        if key == "reserve_pct":
            return f"{(1 - cfg.copy_adaptive_utilization) * 100:g}%"
        if key == "capital":
            text = f"старт {v.usd(self.engine.portfolio.initial_cash)}, свободно {v.usd(self.engine.portfolio.cash)}"
            twin = self._capital_twin()
            if twin is not None:
                text = (f"💼 обычный: {text}\n🛡 осторожный: старт {v.usd(twin.portfolio.initial_cash)}, "
                        f"свободно {v.usd(twin.portfolio.cash)}\nСумма добавится (или снимется) на оба счёта")
            return text
        value = getattr(cfg, key)
        if key.endswith("_pct"):
            return f"{value:g}%"
        if key.endswith("_usd"):
            return f"${value:g}"
        return f"{value:g}"

    def _prompt_setting(self, key: str) -> tuple[str, dict]:
        if key not in v.SETTING_LABEL and key not in v.MAKER_SETTING_LABEL and key not in v.LIVE_SETTING_LABEL:
            return self._settings_screen()
        self._awaiting = {"kind": "setting", "key": key, "at": time.time()}
        return v.setting_prompt(key, self._current_text(key))

    def _confirm_setting(self, key: str, text: str) -> tuple[str, dict]:
        from .engine import validate_setting

        label = {**v.SETTING_LABEL, **v.MAKER_SETTING_LABEL, **v.LIVE_SETTING_LABEL}.get(key, (key, ""))[0]
        is_live = self.live is not None and self.engine is self.live
        try:
            if is_live:
                if key not in v.LIVE_SETTING_KEYS:
                    raise ValueError("эту настройку реального счёта менять нельзя")
                value = validate_setting(key, text)
                token = self._remember({"action": "setting", "key": key, "value": value, "target": "live"})
                return v.confirm(f"💵 Реальный счёт: установить «{label}» = {value:g}%?\n"
                                 "Суммы пересчитаются от баланса на бирже.", token, back="lv:set")
            if key == "capital":
                amount = Decimal(text.replace(" ", "").replace(",", ".").replace("$", "").replace("−", "-"))
                if amount == 0 or not amount.is_finite():
                    raise ValueError("сумма должна быть ненулевой")
                twin = self._capital_twin()
                if self.engine.portfolio.cash + amount < 0 or (twin is not None and twin.portfolio.cash + amount < 0):
                    raise ValueError("нельзя вывести больше свободных денег")
                token = self._remember({"action": "capital", "value": str(amount)})
                word = "Добавить" if amount > 0 else "Снять"
                where = (" на оба учебных счёта: 💼 обычный и 🛡 осторожный (каждому)" if twin is not None else "")
                return v.confirm(f"{word} {v.usd(abs(amount))} учебных денег{where}?\n"
                                 "Это не считается прибылью или убытком, история не изменится. "
                                 "Лимиты пересчитаются от новой суммы.", token)
            if key == "reserve_pct":
                pct = float(text.replace(",", ".").replace("%", "").strip())
                if not 0 <= pct <= 90:
                    raise ValueError("допустимо от 0 до 90")
                value = validate_setting("copy_adaptive_utilization", round(1 - pct / 100, 6))
                token = self._remember({"action": "setting", "key": "copy_adaptive_utilization", "value": value})
                return v.confirm(f"Установить «{label}» = {pct:g}%?", token)
            value = validate_setting(key, text)
        except (ValueError, InvalidOperation) as exc:
            self._awaiting = {"kind": "setting", "key": key, "at": time.time(),
                              **({"target": "live"} if is_live else {})}
            return (f"❌ {v.esc(exc)}\nПопробуйте ещё раз или нажмите «Отмена».",
                    v.kb([v.btn("Отмена", "lv:set" if is_live else "set")]))
        token = self._remember({"action": "setting", "key": key, "value": value})
        if key.endswith("_pct"):
            shown = f"{value:g}%"
        elif key.endswith("_usd"):
            shown = f"${value:g}"
        else:
            shown = f"{value:g}"
        return v.confirm(f"Установить «{label}» = {shown}?", token)

    # ---- real account ----------------------------------------------------------

    LIVE_PREFIXED = ("pos", "pd", "h", "si", "set", "hl", "buy", "bot")
    # Paper pause/resume buttons on a real-account screen mean the real switch.
    LIVE_MAPPED = {"pause": "lv:off", "resume": "lv:on"}

    def _as_live(self, fn, *args) -> tuple[str, dict]:
        """Run a normal screen against the real account and keep its buttons there.

        Handlers are synchronous, so swapping ``self.engine`` cannot interleave
        with another update.
        """
        saved = self.engine
        self.engine = self.live
        try:
            text, keyboard = fn(*args)
        finally:
            self.engine = saved
        return "💵 <b>РЕАЛЬНЫЙ СЧЁТ</b>\n" + text, self._live_keyboard(keyboard)

    def _live_keyboard(self, keyboard: dict) -> dict:
        rows = []
        for row in (keyboard or {}).get("inline_keyboard", []):
            new_row = []
            for button in row:
                data = str(button.get("callback_data", ""))
                if data in self.LIVE_MAPPED:
                    text = "⏹ Остановить реальные деньги" if data == "pause" else "▶️ Запустить реальную торговлю"
                    button = {**button, "text": text, "callback_data": self.LIVE_MAPPED[data]}
                elif data.split(":", 1)[0] in self.LIVE_PREFIXED:
                    button = {**button, "callback_data": "lv:" + data}
                new_row.append(button)
            rows.append(new_row)
        if not any(b.get("callback_data") == "lv" for r in rows for b in r):
            rows.insert(max(0, len(rows) - 1), [v.btn("⬅️ Реальный счёт", "lv")])
        return {"inline_keyboard": rows}

    def _live_settings_screen(self) -> tuple[str, dict]:
        return v.live_settings(self.live.live_view())

    def _live_route(self, rest: str) -> tuple[str, dict]:
        live = self.live
        if live is None:
            return v.live_not_configured()
        head, _, arg = rest.partition(":")
        if head == "pos":
            return self._as_live(lambda: v.positions(live.positions_view(), _int(arg)))
        if head == "pd":
            rows = live.positions_view()
            index = _int(arg)
            return self._as_live(lambda: v.position_detail(rows[index] if 0 <= index < len(rows) else None, index))
        if head == "h":
            kind, period, page = (arg.split(":") + ["all", "d", "0"])[:3]
            return self._as_live(self._history, kind, period, _int(page))
        if head == "hl":
            return self._as_live(lambda: v.health(live.health(), live.verify_accounting(), {}))
        if head == "buy":
            return self._as_live(lambda: v.buys(live.buys_view()))
        if head == "bot":
            return self._as_live(lambda: v.maker_status(live.health(), live.maker_view()))
        if head == "set":
            return self._live_settings_screen()
        if head == "si":
            if arg not in v.LIVE_SETTING_KEYS:
                return self._live_settings_screen()
            self._awaiting = {"kind": "setting", "key": arg, "target": "live", "at": time.time()}
            text, _ = self._as_live(v.setting_prompt, arg, self._live_current_text(arg))
            return text, v.kb([v.btn("Отмена", "lv:set")])
        return self._live_screen(rest)

    def _live_current_text(self, key: str) -> str:
        saved = self.engine
        self.engine = self.live
        try:
            return self._current_text(key)
        finally:
            self.engine = saved

    def _live_screen(self, rest: str) -> tuple[str, dict]:
        live = self.live
        if live is None:
            return v.live_not_configured()
        note = ""
        if rest == "on":
            view = live.live_view()
            if not live.paused:
                note = "Реальный счёт уже включён и торгует."
            elif view.get("unfunded"):
                self._alert = (f"Реальный счёт не включён: на Polymarket {v.usd(view.get('balance'))}, "
                               f"а нужно хотя бы {v.usd(view.get('min_capital'))}. Пополните счёт.")
                return v.live_refused(
                    f"На бирже Polymarket сейчас <b>{v.usd(view.get('balance'))}</b>, а для торговли нужно "
                    f"хотя бы <b>{v.usd(view.get('min_capital'))}</b>.",
                    "Пополните счёт на Polymarket. Бот увидит деньги сам примерно через 30 секунд — "
                    "потом нажмите «▶️ Включить реальный счёт» ещё раз, и придёт подтверждение.")
            elif not view.get("connected") or view.get("error"):
                why = view.get("error") or "нет подключения к бирже"
                self._alert = "Реальный счёт не включён: " + str(why)
                return v.live_refused(v.esc(why), "Бот сам повторяет подключение каждую минуту. "
                                                    "Подробности — в «💵 Реальный счёт».")
            else:
                token = self._remember({"action": "live_on"})
                view = live.live_view()
                return v.confirm(
                    "⚠️ <b>Включить торговлю НАСТОЯЩИМИ деньгами?</b>\n\n"
                    f"Деньги на бирже: {v.usd(view.get('balance'))}\n"
                    f"Бот будет ставить: в один рынок до {v.usd(view.get('window_cap'))}, "
                    f"во все сразу до {v.usd(view.get('total_cap'))}. "
                    f"Если за день потеряет {v.usd(view.get('daily_stop'))} — остановится до завтра.\n\n"
                    "Пока торгуют реальные деньги, учебные счета на паузе, а в чат приходят сообщения "
                    "только реального счёта.\n"
                    "Выключить можно в любой момент первой кнопкой главного меню «⏹ Остановить реальные деньги»: "
                    "бот перестанет ставить, дождётся итогов купленного, сверит баланс с биржей и включит учебные.",
                    token, back="m")
        elif rest == "off":
            if self.switch.mode == "stopping":
                note = ("⏳ Реальный счёт уже выключается: ждём итогов купленного, "
                        "потом сверка баланса и включение учебных счетов.")
            elif self.switch.mode == "paper" and live.paused and live.live_wind_down()["done"]:
                note = "Реальный счёт уже выключен. Сейчас работают учебные счета."
            else:
                self.switch.stop_live()
                note = self._stop_note("⏹ Реальный счёт выключен: новых ставок нет, заявки на бирже отменяются.")
        elif rest == "kill":
            self.switch.stop_live("все заявки отменены вами")
            note = self._stop_note("🛑 Все заявки на бирже отменяются, реальная торговля выключена.")
        text, keyboard = v.live_screen(live.live_view(), live.statistics(), live.health(), self.switch.state())
        return (note + "\n\n" + text if note else text), keyboard

    def _stop_note(self, first: str) -> str:
        if self.switch.mode == "stopping":
            return (first + "\nУже купленное дождётся итога рынка. Потом бот сверит баланс с биржей, "
                    "пришлёт итог и включит учебные счета.")
        return first + "\nУчебные счета работают."

    def _remember(self, action: dict) -> str:
        now = time.time()
        self._pending = {k: a for k, a in self._pending.items() if a["expires"] > now}
        token = secrets.token_hex(4)
        self._pending[token] = {**action, "expires": now + 300}
        return token

    def _apply(self, token: str) -> tuple[str, dict]:
        action = self._pending.pop(token, None)
        if not action or action["expires"] < time.time():
            return "⌛ Подтверждение устарело. Повторите действие.", v.kb([v.btn("⚙️ Настройки", "set")], v.BACK)
        engine = self.engine
        kind = action["action"]
        if kind == "size_mode":
            open_positions = engine.set_copy_size_mode(action["value"])
            text, keyboard = v.settings(engine.settings(), list(ASSETS))
            note = f"✅ Режим размера: {v.MODE_NAME.get(action['value'], action['value'])}."
            if open_positions:
                note += "\nОткрытые позиции сохранили прежний размер; их продажа может не совпасть с кошельком 1:1."
            return note + "\n\n" + text, keyboard
        if kind == "setting":
            if action.get("target") == "live":
                if self.live is None:
                    return self._main()
                self.live.update_setting(action["key"], action["value"])
                text, keyboard = self._live_settings_screen()
                return "✅ Сохранено для реального счёта.\n\n" + text, keyboard
            engine.update_setting(action["key"], action["value"])
            text, keyboard = self._settings_screen()
            return "✅ Сохранено.\n\n" + text, keyboard
        if kind == "live_on":
            if self.live is None:
                return self._main()
            ok, why = self.switch.go_live()
            text, keyboard = self._live_screen("")
            prefix = ("✅ Реальные деньги включены, бот торгует. Учебные счета на паузе, "
                      "в чат приходят сообщения только реального счёта." if ok
                      else "⚠️ Не включилось: " + v.esc(why))
            return prefix + "\n\n" + text, keyboard
        if kind == "capital":
            applied = engine.adjust_capital(action["value"])
            note = f"✅ Учебные деньги: {v.usd(applied, sign=True)}"
            twin = self._capital_twin()
            if twin is not None:
                try:
                    twin.adjust_capital(action["value"])
                    note += " на обоих счетах (💼 обычный и 🛡 осторожный)"
                except ValueError as exc:
                    note += f" на обычном счёте. 🛡 Осторожный не изменён: {v.esc(str(exc))}"
            text, keyboard = v.portfolio(engine.statistics(), engine.capital_view())
            return note + ".\n\n" + text, keyboard
        return self._main()


def _int(value: str) -> int:
    try:
        return max(0, int(str(value).strip()))
    except ValueError:
        return 0
