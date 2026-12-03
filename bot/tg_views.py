"""Telegram screens: pure functions from engine data to (text, keyboard).

Russian, compact, and written for someone who has never seen a trading bot.
Every figure comes from the engine's single accounting source; when a value
is an estimate (no fresh price), the screen says so instead of hiding it.
"""

from __future__ import annotations

import html
import time
from decimal import Decimal, InvalidOperation
from typing import Any

STATUS = {
    "ok": "🟢 Работает",
    "waiting": "🟡 Работает, ждёт подходящий момент",
    "warning": "🟠 Работает, но есть предупреждение",
    "error": "🔴 Проблема — откройте «Проверка системы»",
    "paused": "⏸ На паузе — новые ставки не делаются",
}
COMPONENT_ICON = {"ok": "🟢", "waiting": "🟡", "warning": "🟠", "error": "🔴", "idle": "⚪"}
COMPONENT_NAME = {
    "live": "Реальный счёт",
    "bot": "Бот",
    "data_api": "Лента сделок кошелька",
    "activity": "Лента MERGE/REDEEM",
    "order_book": "Цены на бирже",
    "database": "Сохранение данных",
    "accounting": "Проверка денег",
    "queue": "Очередь событий",
    "valuation": "Оценка ставок",
    "settlement": "Итоги рынков",
    "stream": "Быстрые цены биржи",
    "spot": "Цена BTC",
    "requests": "Работа с заявками",
    "ghost_release": "Отменённые заявки",
    "disk": "Место на диске",
    "tape": "Сделки на рынке",
    "quoting": "Заявки",
    "risk": "Стоп по убыткам",
    "sizing": "Расчёт размера",
    "errors": "Ошибки",
}
MODE_NAME = {
    "adaptive": "ADAPTIVE — от моего баланса",
    "scale": "SCALE — заданный коэффициент",
    "fixed": "FIXED — фиксированное число акций",
    "exact": "EXACT — строго 1:1",
}
OUTCOME = {"up": "Вверх", "down": "Вниз", "yes": "Да", "no": "Нет"}
SIDE = {"BUY": "Покупка", "SELL": "Продажа", "MERGE": "Слияние пар", "SPLIT": "Создание пар", "REDEEM": "Погашение"}
TF = {"5m": "5 мин", "15m": "15 мин", "1h": "1 час", "4h": "4 часа", "1d": "1 день"}

# Machine reason codes stored in the ledger → plain Russian.
REASONS: list[tuple[str, str]] = [
    ("aggregate below minimum", "мелкие сделки не набрали минимальный объём за отведённое время"),
    ("aggregated", "объединено с другими мелкими сделками"),
    ("below minimum", "меньше минимального ордера биржи"),
    ("superseded by opposite wallet action", "кошелёк сделал обратное действие раньше, чем набрался объём"),
    ("superseded by wallet settlement", "кошелёк закрыл рынок (MERGE/REDEEM) раньше, чем набрался объём"),
    ("book worse than slip", "цена в стакане хуже допустимой"),
    ("book worse than wallet", "цена в стакане хуже допустимой"),
    ("empty book", "стакан пуст — купить или продать не у кого"),
    ("spread too wide", "слишком большой разрыв цен покупки и продажи"),
    ("stale book", "стакан давно не обновлялся"),
    ("stale event", "сделка кошелька пришла слишком поздно"),
    ("capped by", "размер уменьшен лимитом"),
    ("not enough cash", "не хватает свободных денег"),
    ("adaptive cash reserve", "сработал резерв безопасности"),
    ("trade cap", "лимит на одну сделку"),
    ("window cap", "лимит на один рынок"),
    ("exposure cap", "лимит общей суммы в позициях"),
    ("paused", "бот был на паузе"),
    ("market closed", "рынок уже закрылся"),
    ("no inventory", "у нас нет этих акций"),
    ("insufficient inventory", "у нас меньше акций, чем нужно для точной копии"),
    ("insufficient book liquidity", "в стакане не хватило объёма для точной копии"),
    ("asset scope", "актив не разрешён для новых покупок"),
    ("metadata timeout", "биржа не прислала данные рынка"),
    ("window unknown", "рынок не найден"),
    ("missing token", "в событии нет идентификатора токена"),
    ("redeem payout or size unknown", "неизвестна выплата погашения"),
    ("not enough to merge", "недостаточно пар для слияния"),
    ("not enough of every outcome to merge", "недостаточно пар для слияния"),
    ("order book HTTP 404", "у рынка больше нет стакана"),
    ("error:", "ошибка обработки"),
    ("price band", "цена вне разрешённого диапазона"),
    ("invalid redeem payout", "некорректная выплата погашения"),
    ("inventory shorter than wallet", "у нас меньше акций, чем у кошелька — обработано сколько было"),
    ("scale unknown", "не удалось рассчитать размер (нет данных о балансе кошелька)"),
    ("wallet redeem", "погашение вслед за кошельком"),
    ("book shorter than the scaled size", "в стакане не хватило объёма"),
    ("capped at holdings", "продали всё, что было"),
]


def esc(value: Any) -> str:
    return html.escape(str(value if value is not None else ""), quote=False)


def reason_ru(reason: str) -> str:
    text = str(reason or "").strip()
    if not text:
        return ""
    parts = []
    for chunk in [c.strip() for c in text.split(";") if c.strip()]:
        for code, ru in REASONS:
            if chunk.startswith(code):
                if code == "capped by":
                    limit = chunk[len("capped by "):]
                    parts.append(f"{ru}: {reason_ru(limit)}")
                elif code == "aggregated":
                    parts.append(ru)
                else:
                    parts.append(ru)
                break
        else:
            parts.append(chunk)
    return esc("; ".join(dict.fromkeys(parts)))


def dec(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None


def usd(value: Any, *, sign: bool = False) -> str:
    num = dec(value)
    if num is None:
        return "—"
    text = f"{abs(num):,.2f}".replace(",", " ")
    if sign:
        prefix = "+" if num > 0 else ("−" if num < 0 else "")
    else:
        prefix = "−" if num < 0 else ""
    return f"{prefix}${text}"


def pct(value: Any, *, sign: bool = True) -> str:
    try:
        num = float(value)
    except (TypeError, ValueError):
        return "—"
    prefix = "+" if sign and num > 0 else ("−" if num < 0 else "")
    return f"{prefix}{abs(num):.2f}%"


def ago(ts: float | None, now: float | None = None) -> str:
    if not ts:
        return "ещё не было"
    delta = max(0.0, (now or time.time()) - float(ts))
    if delta < 60:
        return f"{delta:.0f} с назад"
    if delta < 3600:
        return f"{delta / 60:.0f} мин назад"
    if delta < 86400:
        return f"{delta / 3600:.1f} ч назад"
    return f"{delta / 86400:.1f} дн назад"


def market_name(slug: str) -> str:
    parts = str(slug or "").split("-")
    if len(parts) == 4 and parts[1] == "updown":
        asset, tf = parts[0].upper(), TF.get(parts[2], parts[2])
        try:
            end = int(parts[3]) + {"5m": 300, "15m": 900, "1h": 3600, "4h": 14400, "1d": 86400}[parts[2]]
            return f"{asset} {tf} (до {time.strftime('%H:%M', time.gmtime(end))} UTC)"
        except (KeyError, ValueError):
            return f"{asset} {tf}"
    return esc(slug or "?")


def shares_txt(value: Any) -> str:
    """5 → "5", 5.263158 → "5.26": no trailing zeros."""
    num = (dec(value) or Decimal(0)).quantize(Decimal("0.01"))
    text = f"{num:f}"
    return text.rstrip("0").rstrip(".") if "." in text else text


def outcome_ru(name: str) -> str:
    return OUTCOME.get(str(name or "").lower(), str(name or ""))


def btn(text: str, data: str) -> dict:
    return {"text": text, "callback_data": data[:64]}


def kb(*rows: list[dict]) -> dict:
    return {"inline_keyboard": [list(row) for row in rows if row]}


BACK = [btn("⬅️ Главное меню", "m")]


# ---- screens ---------------------------------------------------------------

def main_menu(health: dict, stats: dict) -> tuple[str, dict]:
    status = STATUS.get(health.get("status", ""), "❔ Неизвестно")
    lines = [
        "🤖 <b>PolyBot — копирование кошелька (PAPER)</b>",
        "Виртуальные деньги, реальных ордеров нет.",
        "",
        f"Статус: {status}",
        f"Капитал: <b>{usd(stats.get('equity'))}</b>"
        + ("" if stats.get("valuation_complete") else " ≈"),
        f"Итог: {usd(stats.get('total_pnl'), sign=True)} ({pct(stats.get('return_pct'))})",
    ]
    if not stats.get("accounting_ok", True):
        lines.append("🔴 Найдено расхождение в учёте — откройте «Здоровье системы».")
    keyboard = kb(
        [btn("📊 Мой портфель", "pf"), btn("🤖 Работа бота", "bot")],
        [btn("📈 Открытые позиции", "pos:0"), btn("📜 История сделок", "h:all:d:0")],
        [btn("💰 Статистика", "st"), btn("🎯 Копируемый кошелёк", "w")],
        [btn("⚙️ Настройки", "set"), btn("🧾 Здоровье системы", "hl")],
        [btn("⚖️ Сравнение стратегий", "cmp"), btn("❓ Помощь", "help")],
    )
    return "\n".join(lines), keyboard


def maker_portfolio(stats: dict, capital: dict, twin: dict | None = None,
                    title: str = "📊 Итоги", cautious: bool = False,
                    paused: bool = False) -> tuple[str, dict]:
    """One account: money, results and where the money is, on one screen."""
    approx = "" if stats.get("valuation_complete") else " ≈"
    dd = stats.get("drawdown") or {}
    avg = stats.get("averages") or {}
    wins, losses = int(stats.get("wins", 0) or 0), int(stats.get("losses", 0) or 0)
    merged = (stats.get("by_outcome") or {}).get("MERGE")
    lines = [
        f"<b>{title}</b>",
        *(["Засчитывает покупку, только если сделка прошла ровно по нашей цене."] if cautious else []),
        "",
        f"💰 На счёте: <b>{usd(stats.get('equity'))}</b>{approx} (старт {usd(stats.get('initial'))})",
        f"📈 Прибыль: <b>{usd(stats.get('total_pnl'), sign=True)}</b> ({pct(stats.get('return_pct'))})",
        f"   ✔️ зафиксировано: {usd(stats.get('realized'), sign=True)}",
        f"   ⏳ в идущих рынках: {usd(stats.get('unrealized'), sign=True)}{approx}",
        f"📅 Сегодня (UTC): {usd(stats.get('day_pnl'), sign=True)}{approx}",
        "",
        f"🏁 Рынков: {stats.get('markets', 0)} · ✅ в плюс {wins} · 🔻 в минус {losses}",
    ]
    if wins or losses:
        lines.append(f"   в среднем: плюс {usd(avg.get('avg_win'), sign=True)} · минус {usd(avg.get('avg_loss'), sign=True)}")
    if merged is not None:
        lines.append(f"🔁 Обмен пар на $1 принёс: {usd(merged, sign=True)}")
    lines.append(f"📉 Самое большое падение: {usd(-(dec(dd.get('max_usd')) or 0), sign=True)} "
                 f"({pct(-(dd.get('max_pct') or 0))})")
    if twin is not None:
        lines.append(f"🛡 Осторожный счёт: {usd(twin.get('total_pnl'), sign=True)} ({pct(twin.get('return_pct'))})")
    lines += [
        "",
        "<b>Где деньги сейчас</b>",
        f"💵 свободно {usd(capital.get('cash'))} · 🔒 в заявках {usd(capital.get('locked_in_orders'))}"
        f" · 📦 в ставках {usd(capital.get('positions_value'))}",
        f"Можно вложить ещё {usd(capital.get('available_for_new'))} "
        f"(до {usd(capital.get('window_cap'))} в рынок, до {usd(capital.get('total_cap'))} всего)",
    ]
    if cautious:
        rows = [[btn("⚖️ Сравнить с обычным", "cmp")],
                [btn("▶️ Запустить осторожный счёт", "mk:resume") if paused
                 else btn("⏸ Пауза осторожного счёта", "mk:pause")],
                [btn("🔄 Обновить", "tw")]]
        return "\n".join(lines), kb(*rows, BACK)
    rows = [[btn("📈 Ставки сейчас", "pos:0"), btn("📜 История", "h:all:d:0")]]
    if twin is not None:
        rows.append([btn("🛡 Осторожный счёт", "tw"), btn("⚖️ Сравнить оба", "cmp")])
    rows.append([btn("🔄 Обновить", "pf")])
    return "\n".join(lines), kb(*rows, BACK)


def portfolio(stats: dict, capital: dict) -> tuple[str, dict]:
    if capital.get("maker"):
        return maker_portfolio(stats, capital)
    estimate = not stats.get("valuation_complete")
    dd = stats.get("drawdown") or {}
    lines = [
        "📊 <b>Мой портфель</b>",
        "",
        f"Общий капитал: <b>{usd(stats.get('equity'))}</b>" + (" ≈" if estimate else ""),
        f"Стартовый капитал: {usd(stats.get('initial'))}",
        "",
        f"💵 Свободные деньги: {usd(capital.get('cash'))}",
        f"🛟 Резерв безопасности: {usd(capital.get('safety_reserve'))}",
        f"✅ Доступно для новых сделок: {usd(capital.get('available_for_new'))}",
        f"📦 В открытых позициях: {usd(capital.get('positions_value'))}"
        f" ({capital.get('positions_count', 0)} шт.)",
    ]
    if dec(capital.get("locked_in_orders")):
        lines.append(f"🔒 Заблокировано в заявках: {usd(capital.get('locked_in_orders'))}")
    lines += [
        "",
        f"Сегодня: {usd(stats.get('day_pnl'), sign=True)}"
        + (" ≈" if estimate else ""),
        f"Общая прибыль: {usd(stats.get('total_pnl'), sign=True)} ({pct(stats.get('return_pct'))})",
        f"  • реализовано: {usd(stats.get('realized'), sign=True)}",
        f"  • не реализовано: {usd(stats.get('unrealized'), sign=True)}",
        f"Комиссии уплачено: {usd(stats.get('fees'))}",
        f"Просадка: сейчас {pct(-(dd.get('current_pct') or 0))}, максимум {pct(-(dd.get('max_pct') or 0))}",
    ]
    if estimate:
        lines.append("\n≈ Для части позиций нет свежей цены: оценка по последней известной цене или цене входа.")
    return "\n".join(lines), kb([btn("📈 Позиции", "pos:0"), btn("💰 Статистика", "st")], [btn("🔄 Обновить", "pf")], BACK)


def bot_status(health: dict, info: dict) -> tuple[str, dict]:
    status = health.get("status", "")
    fates = info.get("fates") or {}
    lat = info.get("latency") or {}
    lines = [
        "🤖 <b>Работа бота</b>",
        "",
        f"Статус: {STATUS.get(status, status)}",
        "Режим: PAPER (виртуальная торговля, реальных ордеров нет)",
        f"Кошелёк: <code>{info.get('wallet', '')}</code>",
        f"Активы для новых покупок: {', '.join(info.get('assets') or [])}",
        f"Размер сделок: {MODE_NAME.get(info.get('size_mode', ''), info.get('size_mode', ''))}",
        f"Последнее событие кошелька: {ago(info.get('last_event_at'))}",
        "",
        "Обработано событий:",
        f"  ✅ исполнено {fates.get('EXECUTED', 0)} · ⚠️ частично {fates.get('PARTIAL', 0)}",
        f"  ⏭ пропущено {fates.get('SKIPPED', 0)} · ❌ ошибок {fates.get('FAILED', 0)}",
        f"  ⏳ в очереди {fates.get('PENDING', 0)} · 🧩 ждут объединения {fates.get('QUEUED', 0)}",
    ]
    total = lat.get("total") or {}
    if total.get("p50") is not None:
        lines.append(
            f"\nЗадержка копии: обычно {total['p50']:.1f} с, медленно {total['p95']:.1f} с "
            "(в основном это задержка публикации сделок самим Polymarket)."
        )
    toggle = btn("▶️ Запустить", "resume") if status == "paused" else btn("⏸ Пауза", "pause")
    return "\n".join(lines), kb([toggle, btn("🔄 Обновить", "bot")], [btn("🧾 Здоровье системы", "hl")], BACK)


def _pnl_text(row: dict) -> str:
    """Result of an open lot: live, estimated at the last price, or awaiting the result."""
    if row.get("unrealized") is not None and not row.get("ended"):
        return usd(row["unrealized"], sign=True)
    estimate = row.get("estimate")
    if row.get("ended"):
        return ("рынок закончился, ждём официальный итог"
                + (f" · примерно {usd(estimate, sign=True)}" if estimate is not None else ""))
    return f"≈ {usd(estimate, sign=True)} (примерно, по последней цене)" if estimate is not None else "≈ цены пока нет"


def positions(rows: list[dict], page: int, per_page: int = 6) -> tuple[str, dict]:
    """Short: one block per market, how many shares of each side and the result right now."""
    if not rows:
        return ("📈 <b>Открытые ставки</b>\n\nСейчас ничего не куплено — "
                "ставки появятся, когда бот что-то купит."), kb([btn("🔄 Обновить", "pos:0")], BACK)
    markets: dict[str, list[dict]] = {}
    for row in rows:
        markets.setdefault(row["slug"], []).append(row)
    slugs = list(markets)
    pages = max(1, (len(slugs) + per_page - 1) // per_page)
    page = max(0, min(page, pages - 1))

    def result(lots: list[dict]) -> Decimal:
        return sum((dec(r.get("estimate")) or Decimal(0) for r in lots), Decimal(0))

    def rough(lots: list[dict]) -> bool:
        return any(r.get("mark_source") != "best_bid" for r in lots)

    total = result(rows)
    lines = [f"📈 <b>Открытые ставки</b> · сейчас <b>{usd(total, sign=True)}</b>{' ≈' if rough(rows) else ''}", ""]
    for slug in slugs[page * per_page:(page + 1) * per_page]:
        lots = markets[slug]
        pnl = result(lots)
        icon = "🟢" if pnl > 0 else ("🔴" if pnl < 0 else "⚪️")
        sides = " · ".join(
            f"{outcome_ru(r['outcome'])} {shares_txt(r['shares'])} шт по {(dec(r['avg_price']) or 0) * 100:.0f}¢"
            for r in sorted(lots, key=lambda r: str(r["outcome"]).lower() != "up"))
        if any(r.get("ended") for r in lots):
            state = f"рынок закончился, ждём итог · примерно {usd(pnl, sign=True)}"
        else:
            state = f"сейчас {usd(pnl, sign=True)}{' ≈' if rough(lots) else ''}"
        lines.append(f"{icon} <b>{market_name(slug)}</b>\n   {sides}\n   {state}")
    lines.append("\n«Сейчас» — если продать по текущей цене. В конце рынка победившая сторона платит $1 за акцию.")
    nav = []
    if page > 0:
        nav.append(btn("◀️", f"pos:{page - 1}"))
    if page < pages - 1:
        nav.append(btn("▶️", f"pos:{page + 1}"))
    return "\n".join(lines), kb(nav, [btn("🔄 Обновить", f"pos:{page}")], BACK)


def position_detail(row: dict | None, index: int) -> tuple[str, dict]:
    if row is None:
        return "Эта ставка уже закрыта.", kb([btn("⬅️ К ставкам", "pos:0")], BACK)
    shares = dec(row["shares"]) or Decimal(0)
    cost = (dec(row["cost"]) or Decimal(0)) + (dec(row["fees"]) or Decimal(0))
    source = {"best_bid": "свежая цена", "cached_bid": "последняя известная цена",
              "entry_fallback": "свежей цены нет, взята цена покупки"}.get(row.get("mark_source"), "")
    lines = [
        f"🔎 <b>{market_name(row['slug'])}</b>",
        f"Ставка: «{outcome_ru(row['outcome'])}»",
        "",
        f"Куплено: {shares:.2f} акций по {dec(row['avg_price']) * 100:.1f}¢ в среднем",
        f"Потрачено: {usd(cost)}",
        f"Сейчас одна акция стоит: {dec(row['mark']) * 100:.1f}¢ ({source}"
        + (f", {row['mark_age_s']:.0f} с назад" if row.get("mark_age_s") is not None else "") + ")",
        f"Если продать сейчас: {usd(row['value'])}",
        f"Прибыль сейчас: {_pnl_text(row)}",
        "",
        f"Если победит «{outcome_ru(row['outcome'])}» — вернётся {usd(shares)}. Если нет — $0.",
    ]
    return "\n".join(lines), kb([btn("⬅️ К ставкам", "pos:0"), btn("🔄", f"pd:{index}")], BACK)


HIST_FILTERS = [("all", "Все"), ("exec", "✅"), ("part", "⚠️"), ("skip", "⏭"), ("err", "❌")]
HIST_PERIODS = [("d", "Сутки"), ("w", "Неделя"), ("a", "Всё")]
STATUS_ICON = {"FILLED": "✅", "PARTIAL": "⚠️", "SKIPPED": "⏭"}


def history(rows: list[dict], total: int, kind: str, period: str, page: int, per_page: int) -> tuple[str, dict]:
    title = dict(HIST_FILTERS).get(kind, "Все")
    lines = [f"📜 <b>История сделок</b> · {dict(HIST_PERIODS).get(period, '')} · {title} ({total})", ""]
    if not rows:
        lines.append("За этот период таких событий нет.")
    for row in rows:
        status = row.get("status", "")
        icon = "❌" if status == "SKIPPED" and str(row.get("reason", "")).startswith("error:") else STATUS_ICON.get(status, "•")
        stamp = time.strftime("%d.%m %H:%M", time.gmtime(float(row.get("ts") or 0)))
        action = SIDE.get(row.get("side", ""), row.get("side", ""))
        head = f"{icon} {stamp} {action} {outcome_ru(row.get('outcome', ''))} · {market_name(row.get('slug', ''))}"
        if status in ("FILLED", "PARTIAL"):
            size, price = dec(row.get("our_size")) or 0, dec(row.get("our_price")) or 0
            body = f"   {size:.2f} шт × {price:.3f} (кошелёк {dec(row.get('wallet_size')) or 0:.2f} × {dec(row.get('wallet_price')) or 0:.3f})"
            note = reason_ru(row.get("reason", ""))
            if note and status == "PARTIAL":
                body += f"\n   ⚠️ {note}"
            elif note and "объединено" in note:
                body += "\n   🧩 объединено с мелкими сделками"
        else:
            body = f"   причина: {reason_ru(row.get('reason', '')) or '—'}"
        lines.append(head + "\n" + body)
    filters = [btn(("•" if k == kind else "") + label, f"h:{k}:{period}:0") for k, label in HIST_FILTERS]
    periods = [btn(("•" if p == period else "") + label, f"h:{kind}:{p}:0") for p, label in HIST_PERIODS]
    nav = []
    if page > 0:
        nav.append(btn("◀️ Новее", f"h:{kind}:{period}:{page - 1}"))
    if (page + 1) * per_page < total:
        nav.append(btn("Старее ▶️", f"h:{kind}:{period}:{page + 1}"))
    return "\n".join(lines)[:3900], kb(filters, periods, nav, BACK)


def statistics(stats: dict) -> tuple[str, dict]:
    avg = stats.get("averages") or {}
    dd = stats.get("drawdown") or {}
    estimate = "" if stats.get("valuation_complete") else " ≈"
    wins, losses = int(stats.get("wins", 0) or 0), int(stats.get("losses", 0) or 0)
    lines = [
        "💰 <b>Результаты</b>",
        "",
        f"Заработано всего: <b>{usd(stats.get('total_pnl'), sign=True)}</b> ({pct(stats.get('return_pct'))})",
        f"  • уже точно: {usd(stats.get('realized'), sign=True)} — закрытые рынки и обмен пар на $1",
        f"  • пока примерно: {usd(stats.get('unrealized'), sign=True)}{estimate} — рынки, которые ещё идут",
        f"Комиссии бирже: {usd(stats.get('fees'))}",
        f"Самое большое падение от максимума: {usd(dd.get('max_usd'))} ({pct(-(dd.get('max_pct') or 0))})",
    ]
    if stats.get("return_on_turnover_pct") is not None:
        lines.append(f"С каждого потраченного доллара: {pct(stats.get('return_on_turnover_pct'))} "
                     f"(всего на покупки потрачено {usd(stats.get('turnover'))})")
    lines += [
        "",
        f"Закрыто рынков: {stats.get('markets', 0)}",
        f"  ✅ в плюс: {wins} · 🔻 в минус: {losses} · удачных {stats.get('win_rate_pct', 0)}%",
        f"  удачный в среднем: {usd(avg.get('avg_win'), sign=True)} · неудачный в среднем: {usd(avg.get('avg_loss'), sign=True)}",
    ]
    win_avg, loss_avg = dec(avg.get("avg_win")), dec(avg.get("avg_loss"))
    if losses > wins and win_avg and loss_avg and win_avg > abs(loss_avg):
        lines.append("Неудачных рынков больше, но удачные крупнее — так эта стратегия и зарабатывает.")
    breakdown = stats.get("breakdown") or []
    if breakdown:
        lines.append("\nПо рынкам:")
        for row in breakdown[:6]:
            asset, _, tf = str(row["bucket"]).partition(" ")
            lines.append(f"  {asset} {TF.get(tf, tf)}: {row['markets']} рынков, в плюс {row['wins']}, итог {usd(row['pnl'], sign=True)}")
    outcomes = stats.get("by_outcome") or {}
    if outcomes:
        lines.append("\nОткуда прибыль:")
        for name, value in sorted(outcomes.items()):
            label = ("обмен пар «Вверх+Вниз» на $1" if name == "MERGE"
                     else f"ставки «{outcome_ru(name)}», дождавшиеся итога")
            lines.append(f"  {label}: {usd(value, sign=True)}")
    reasons = stats.get("skip_reasons") or []
    if reasons:
        lines.append("\nЧастые причины пропуска:")
        for reason, count in reasons[:5]:
            lines.append(f"  {count} × {reason_ru(reason)}")
    return "\n".join(lines)[:3900], kb([btn("🔄 Обновить", "st")], BACK)


def wallet(info: dict) -> tuple[str, dict]:
    lines = [
        "🎯 <b>Копируемый кошелёк</b>",
        "",
        f"Сейчас: <code>{info['active']}</code>",
        "Баланс и позиции общие; история сделок ведётся отдельно по каждому кошельку.",
        "",
    ]
    for profile in info.get("profiles") or []:
        address = str(profile.get("address") or "")
        counts = profile.get("counts") or {}
        marker = "●" if address == info["active"] else "○"
        lines.append(
            f"{marker} <code>{address[:10]}…{address[-6:]}</code> · ✅{counts.get('FILLED', 0)} "
            f"⚠️{counts.get('PARTIAL', 0)} ⏭{counts.get('SKIPPED', 0)}"
        )
    return "\n".join(lines), kb(
        [btn("✏️ Сменить кошелёк", "wadd"), btn("🔍 Проверить адрес", "wchk")],
        [btn("📜 История этого кошелька", "h:all:a:0")],
        BACK,
    )


def wallet_probe(result: dict, *, offer_switch: bool) -> tuple[str, dict]:
    if not result.get("valid"):
        return f"❌ Адрес не подходит: {esc(result.get('reason', ''))}", kb([btn("✏️ Ввести снова", "wadd")], BACK)
    lines = [f"Адрес: <code>{result['address']}</code>", "Формат правильный."]
    if not result.get("reachable"):
        lines.append("⚠️ Не удалось проверить активность (API не ответил).")
    elif result.get("recent_trades"):
        name = f" ({esc(result['name'])})" if result.get("name") else ""
        lines.append(f"Найдены публичные сделки{name}; последняя {ago(result.get('last_trade_ts'))}.")
    else:
        lines.append("⚠️ Публичных сделок у этого адреса не найдено.")
    rows = []
    if offer_switch:
        lines.append("\nПереключить копирование на этот кошелёк? Открытые позиции останутся, "
                     "новые сделки будут повторяться с нового адреса.")
        rows.append([btn("✅ Да, переключить", f"wsw:{result['address']}"), btn("Отмена", "w")])
    rows.append(BACK)
    return "\n".join(lines), kb(*rows)


SETTING_LABEL = {
    "copy_scale": ("Коэффициент SCALE", "Во сколько раз меньше кошелька покупать в режиме SCALE (0.1 = 10%)."),
    "copy_shares": ("Размер FIXED, акций", "Сколько акций покупать на каждую сделку в режиме FIXED."),
    "reserve_pct": ("Резерв безопасности, %", "Часть капитала, которую ADAPTIVE никогда не тратит на новые сделки."),
    "copy_max_trade_pct": ("Лимит на сделку, %", "Максимум капитала на одну сделку. 0 — без лимита."),
    "copy_max_market_pct": ("Лимит на рынок, %", "Максимум капитала в одном рынке. 0 — без лимита."),
    "copy_max_exposure_pct": ("Лимит всех позиций, %", "Максимум капитала во всех открытых позициях. 0 — без лимита."),
    "copy_max_slip": ("Допуск цены", "Насколько дороже кошелька можно купить (0.03 = на 3 цента)."),
    "capital": ("Добавить или снять учебные деньги", "Отправьте, например, +100 чтобы добавить $100 или −100 чтобы снять. Это не считается прибылью или убытком."),
}


def settings(cfg: dict, assets_all: list[str]) -> tuple[str, dict]:
    reserve = round((1 - float(cfg["copy_adaptive_utilization"])) * 100, 1)
    lines = [
        "⚙️ <b>Настройки</b>",
        "",
        f"Размер сделок: <b>{MODE_NAME.get(cfg['copy_size_mode'], cfg['copy_size_mode'])}</b>",
        f"  коэффициент SCALE: {cfg['copy_scale']:g} · FIXED: {cfg['copy_shares']:g} шт",
        f"Резерв безопасности: {reserve:g}%",
        f"Лимиты: сделка {cfg['copy_max_trade_pct']:g}% · рынок {cfg['copy_max_market_pct']:g}% · "
        f"все позиции {cfg['copy_max_exposure_pct']:g}%",
        f"Допуск цены: {cfg['copy_max_slip']:g}",
        f"Активы для новых покупок: {', '.join(cfg['enabled_assets'])}",
        f"Объединение мелких сделок: {'вкл' if cfg['copy_aggregate'] else 'выкл'}",
        f"Уведомления о каждой сделке: {'вкл' if cfg['notify_fills'] else 'выкл'}",
        "",
        "Язык интерфейса: русский.",
    ]
    return "\n".join(lines), kb(
        [btn("📐 Режим размера", "sm")],
        [btn("🔢 SCALE", "si:copy_scale"), btn("📦 FIXED", "si:copy_shares"), btn("🛟 Резерв", "si:reserve_pct")],
        [btn("💵 На сделку", "si:copy_max_trade_pct"), btn("🏷 На рынок", "si:copy_max_market_pct")],
        [btn("📊 Все позиции", "si:copy_max_exposure_pct"), btn("🎯 Допуск цены", "si:copy_max_slip")],
        [btn("🪙 Активы", "sa"), btn("💰 Капитал", "si:capital")],
        [btn("💡 Рекомендации для моего баланса", "adv")],
        [btn(("🧩 Объединение: вкл" if cfg["copy_aggregate"] else "🧩 Объединение: выкл"), "tg:copy_aggregate"),
         btn(("🔔 Сделки: вкл" if cfg["notify_fills"] else "🔕 Сделки: выкл"), "tg:notify_fills")],
        BACK,
    )


def advice(data: dict) -> tuple[str, dict]:
    lines = ["💡 <b>Рекомендации для вашего баланса</b>", "",
             f"Капитал (консервативно): {usd(data.get('equity'))}"]
    if data.get("wallet_value"):
        lines.append(f"Капитал копируемого кошелька: {usd(data.get('wallet_value'))}")
    lines.append("")
    lines += [f"• {esc(tip)}" for tip in data.get("tips") or []]
    lines.append("\nБаланс можно изменить: ⚙️ Настройки → 💰 Капитал (+сумма или −сумма).")
    return "\n".join(lines), kb([btn("💰 Изменить капитал", "si:capital")], [btn("⬅️ Настройки", "set")], BACK)


def size_modes(current: str) -> tuple[str, dict]:
    lines = [
        "📐 <b>Режим размера сделок</b>",
        "",
        "ADAPTIVE — размер пропорционален моему балансу относительно баланса кошелька; часть капитала в резерве. Рекомендуется.",
        "SCALE — размер кошелька × заданный коэффициент.",
        "FIXED — всегда одинаковое число акций.",
        "EXACT — столько же акций, сколько у кошелька; если не хватает денег — пропуск.",
        "",
        "Уже открытые позиции не меняются.",
    ]
    rows = [[btn(("✓ " if mode == current else "") + mode.upper(), f"smy:{mode}")]
            for mode in ("adaptive", "scale", "fixed", "exact")]
    return "\n".join(lines), kb(*rows, [btn("⬅️ Настройки", "set")])


def assets(selected: list[str], assets_all: list[str]) -> tuple[str, dict]:
    text = ("🪙 <b>Активы для новых покупок</b>\n\nНажмите, чтобы включить или выключить. "
            "Закрытие и погашение старых позиций других активов работает всегда.")
    rows, row = [], []
    for asset in assets_all:
        row.append(btn(("✅ " if asset in selected else "▫️ ") + asset, f"sat:{asset}"))
        if len(row) == 3:
            rows.append(row)
            row = []
    rows.append(row)
    return text, kb(*rows, [btn("⬅️ Настройки", "set")])


def setting_prompt(key: str, current: str) -> tuple[str, dict]:
    label, explain = {**SETTING_LABEL, **MAKER_SETTING_LABEL, **LIVE_SETTING_LABEL}[key]
    return (f"✏️ <b>{label}</b>\n{explain}\n\nСейчас: {current}\nОтправьте новое значение сообщением.",
            kb([btn("Отмена", "set")]))


def confirm(text: str, token: str, back: str = "set") -> tuple[str, dict]:
    return text, kb([btn("✅ Подтвердить", f"ok:{token}"), btn("Отмена", back)])


def health(h: dict, accounting: dict, latency: dict) -> tuple[str, dict]:
    lines = [f"🧾 <b>Проверка системы</b>: {STATUS.get(h.get('status', ''), h.get('status', ''))}",
             "🟢 всё хорошо · 🟡 ждёт, это нормально · 🟠 стоит присмотреться · 🔴 проблема", ""]
    for comp in h.get("components") or []:
        lines.append(f"{COMPONENT_ICON.get(comp['status'], '•')} {COMPONENT_NAME.get(comp['name'], comp['name'])}: {esc(comp['text'])}")
    if accounting and not accounting.get("ok"):
        lines.append(f"\n❌ Деньги в учёте не сходятся (проверено {ago(accounting.get('checked_at'))}):")
        for problem in (accounting.get("problems") or [])[:3]:
            lines.append(f"  ⚠️ {esc(problem)}")
    stages = [("detection", "появление сделки в API"), ("decision", "решение"),
              ("execution", "до записи результата")]
    shown = [(label, latency.get(key) or {}) for key, label in stages]
    if any(v.get("p50") is not None for _, v in shown):
        lines.append("\nЗадержка (обычно / медленно):")
        for label, values in shown:
            if values.get("p50") is not None:
                lines.append(f"  {label}: {values['p50']:.2f} / {values['p95']:.2f} с")
    lines.append(f"\nПроверено в {time.strftime('%H:%M:%S', time.gmtime(h.get('checked_at') or time.time()))} UTC"
                 f" · бот работает без перезапуска {float(h.get('uptime_s') or 0) / 3600:.1f} ч")
    return "\n".join(lines), kb([btn("🔄 Проверить сейчас", "hl")], BACK)


HELP_TOPICS = {
    "buttons": ("Что делают кнопки", [
        "📊 Мой портфель — сколько денег, где они и общий результат.",
        "🤖 Работа бота — статус, какой кошелёк копируется, пауза/запуск.",
        "📈 Открытые позиции — что сейчас куплено и сколько это стоит.",
        "📜 История сделок — каждое действие кошелька и что сделал бот (с причиной пропуска).",
        "💰 Статистика — прибыль, доля удачных рынков, просадка.",
        "🎯 Копируемый кошелёк — сменить или проверить адрес.",
        "⚙️ Настройки — размер сделок, лимиты риска, активы, уведомления.",
        "🧾 Здоровье системы — работает ли лента, стакан, база и сверка баланса.",
    ]),
    "terms": ("Словарь терминов", [
        "PAPER — виртуальная торговля: всё как по-настоящему, но без реальных денег.",
        "Акция (share) — ставка на исход. Выиграл — $1, проиграл — $0.",
        "Стакан — список текущих предложений купить и продать.",
        "Спред — разница между лучшей ценой покупки и продажи.",
        "Реализованная прибыль — уже зафиксированная продажей или погашением.",
        "Нереализованная — сколько бы получили, продав открытые позиции сейчас.",
        "MERGE — обмен пары «Вверх+Вниз» на $1. REDEEM — погашение после итога рынка.",
        "Просадка — насколько капитал упал от своего максимума.",
    ]),
    "copy": ("Как работает копирование", [
        "1. Бот каждые ~0.5 с читает публичную ленту сделок кошелька.",
        "2. Каждая новая сделка получает уникальный номер: повтор не исполнится дважды.",
        "3. Размер пересчитывается под ваш баланс (режим ADAPTIVE) и лимиты риска.",
        "4. Покупка идёт по реальному стакану, но не дороже цены кошелька + допуск.",
        "5. Мелкие сделки ниже минимума биржи объединяются с похожими и исполняются одной заявкой.",
        "6. Polymarket публикует сделки с задержкой (обычно 5–12 с), поэтому копия всегда немного позже.",
    ]),
    "pnl": ("Как считается прибыль", [
        "Капитал = свободные деньги + стоимость открытых позиций по текущей цене покупателя.",
        "Итог = капитал − стартовый капитал. Доходность = итог / стартовый капитал.",
        "Каждая операция пишется в журнал; бот регулярно сверяет журнал с балансом.",
        "Комиссия списывается один раз при сделке.",
        "Знак ≈ означает, что для части позиций нет свежей цены.",
    ]),
    "skips": ("Почему сделка может быть пропущена", [
        "Цена в стакане ушла дальше допуска — копия была бы заметно хуже кошелька.",
        "Сделка меньше минимального ордера и не набралась в объединении.",
        "Не хватает денег или сработал лимит риска.",
        "Рынок уже закрылся, стакан пуст или давно не обновлялся.",
        "Актив не разрешён для новых покупок.",
        "Бот был на паузе.",
        "Каждая причина видна в «История сделок».",
    ]),
    "settings": ("Как изменить настройки", [
        "Откройте ⚙️ Настройки, выберите пункт и отправьте число сообщением.",
        "Перед применением бот попросит подтверждение.",
        "Настройки сохраняются и действуют после перезапуска.",
        "Реальный режим (LIVE) включить нельзя — бот только виртуальный.",
    ]),
}


def _account_lines(title: str, stats: dict, health: dict) -> list[str]:
    estimate = "" if stats.get("valuation_complete") else " ≈"
    fates = stats.get("fates") or {}
    return [
        f"<b>{title}</b> — {STATUS.get(health.get('status', ''), health.get('status', ''))}",
        f"  капитал {usd(stats.get('equity'))}{estimate} из {usd(stats.get('initial'))}",
        f"  итог {usd(stats.get('total_pnl'), sign=True)} ({pct(stats.get('return_pct'))})"
        f" · реализовано {usd(stats.get('realized'), sign=True)}",
        f"  комиссии {usd(stats.get('fees'))} · закрытых рынков {stats.get('markets', 0)}"
        f" (в плюс {stats.get('wins', 0)})",
    ] + ([f"  копий исполнено {fates.get('EXECUTED', 0) + fates.get('PARTIAL', 0)}"] if fates else [])


def compare(copy_stats: dict, copy_health: dict, maker_stats: dict | None,
            maker_health: dict | None) -> tuple[str, dict]:
    lines = ["⚖️ <b>Сравнение стратегий</b> (оба счёта виртуальные)", ""]
    lines += _account_lines("📋 Копия сделок (тейкер)", copy_stats, copy_health)
    lines.append("")
    rows = []
    if maker_stats is None:
        lines.append("🏗 Мейкер-счёт выключен (MAKER_PAPER=false).")
    else:
        lines += _account_lines("🏗 Мейкер-стратегия (как кошельки)", maker_stats, maker_health or {})
        paused = (maker_health or {}).get("status") == "paused"
        rows.append([btn("▶️ Запустить мейкер-счёт", "mk:resume") if paused
                     else btn("⏸ Пауза мейкер-счёта", "mk:pause")])
    lines += [
        "",
        "Почему два счёта: кошельки зарабатывают как мейкеры — заранее ставят заявки и",
        "продают спред. Копия покупает после них по худшей цене с комиссией. Мейкер-счёт",
        "повторяет их способ торговли на тех же рынках. Сравнивайте итог за 1–2 суток.",
    ]
    return "\n".join(lines), kb(*rows, [btn("🔄 Обновить", "cmp")], BACK)


def _edge_lines(report: list[dict] | None) -> list[str]:
    out = []
    for r in report or []:
        if not r.get("fills"):
            continue
        p = 100 * r["pnl"] / r["spent"] if r["spent"] else 0.0
        out.append(f"    купил {r['bucket']}: потрачено {usd(r['spent'])} → {usd(r['pnl'], sign=True)} ({p:+.1f}%)")
    return out or ["    пока нет закрытых рынков"]


def _twin_lines(title: str, stats: dict, health: dict) -> list[str]:
    estimate = "" if stats.get("valuation_complete") else " ≈"
    return [
        f"<b>{title}</b> — {STATUS.get(health.get('status', ''), health.get('status', ''))}",
        f"  на счёте {usd(stats.get('equity'))}{estimate} (начали с {usd(stats.get('initial'))})",
        f"  заработано {usd(stats.get('total_pnl'), sign=True)} ({pct(stats.get('return_pct'))})",
        f"  закрыто рынков {stats.get('markets', 0)}, из них в плюс {stats.get('wins', 0)}",
    ]


def twin_compare(main_stats: dict, main_health: dict, twin_stats: dict, twin_health: dict,
                 main_report: list[dict] | None = None, twin_report: list[dict] | None = None) -> tuple[str, dict]:
    lines = [
        "⚖️ <b>Два учебных счёта</b> (деньги виртуальные)",
        "",
        "Бот один и тот же и торгует одинаково. Разница только в том, насколько строго",
        "считается, купили бы мы на самом деле:",
        "💼 обычный — считает чуть оптимистичнее;",
        "🛡 осторожный — засчитывает покупку, только если по нашей цене реально прошла сделка.",
        "С настоящими деньгами результат, скорее всего, будет где-то между ними.",
        "",
    ]
    lines += _twin_lines("💼 Обычный счёт", main_stats, main_health)
    lines += ["  Насколько дёшево бот покупал по сравнению со своей оценкой:"] + _edge_lines(main_report)
    lines.append("")
    lines += _twin_lines("🛡 Осторожный счёт", twin_stats, twin_health)
    lines += ["  Насколько дёшево бот покупал по сравнению со своей оценкой:"] + _edge_lines(twin_report)
    lines += ["", "На реальные деньги стоит переходить, когда в плюсе и осторожный счёт — на сотнях рынков."]
    paused = twin_health.get("status") == "paused"
    rows = [[btn("▶️ Запустить осторожный счёт", "mk:resume") if paused
             else btn("⏸ Пауза осторожного счёта", "mk:pause")]]
    return "\n".join(lines), kb(*rows, [btn("🔄 Обновить", "cmp")], BACK)


def live_state_text(view: dict) -> str:
    if view.get("unfunded"):
        return "⏳ ждёт пополнения — " + esc(view.get("error") or "")
    if view.get("error"):
        return "🔴 остановлен — " + esc(view["error"])
    if not view.get("connected"):
        return "не подключён к бирже"
    if view.get("trading"):
        return "🟢 ТОРГУЕТ настоящими деньгами"
    return "⏸ подключён, торговля выключена"


def live_not_configured() -> tuple[str, dict]:
    return ("💵 <b>Реальный счёт не настроен.</b>\n\nНужны переменные Railway LIVE_ENABLED=true, "
            "POLYMARKET_DEPOSIT_WALLET, POLYMARKET_PRIVATE_KEY, POLYMARKET_RELAYER_API_KEY и "
            "POLYMARKET_RELAYER_API_KEY_ADDRESS (см. docs/LIVE_RU.md)."), kb(BACK)


def live_refused(reason: str, what_to_do: str) -> tuple[str, dict]:
    """Short, clear screen when real trading cannot be switched on yet."""
    return ("⛔ <b>Реальный счёт НЕ включён</b>\n\n"
            f"Причина: {reason}\n\n{what_to_do}\n\n"
            "Пока работают учебные счета, как и раньше."), kb(
        [btn("▶️ Включить реальный счёт", "lv:on")],
        [btn("💵 Реальный счёт", "lv")],
        BACK,
    )


def on_off_row() -> list[dict]:
    """Two separate buttons, always in the same place."""
    return [btn("▶️ Включить реальный счёт", "lv:on"), btn("⏹ Выключить реальный счёт", "lv:off")]


def mode_line(mode: str) -> str:
    return {"live": "Режим: 💵 <b>РЕАЛЬНЫЕ деньги</b>",
            "stopping": "Режим: ⏳ <b>реальный счёт выключается</b>"}.get(
        mode, "Режим: 📘 <b>учебные деньги</b> (реальный счёт выключен)")


def wind_down_text(switch: dict) -> list[str]:
    """What the real account still finishes before paper trading comes back."""
    if (switch or {}).get("mode") != "stopping":
        return []
    wd = switch.get("wind_down") or {}
    left = []
    if wd.get("open_markets"):
        left.append(f"итог рынков: {len(wd['open_markets'])}")
    if wd.get("orders"):
        left.append(f"снятие заявок: {wd['orders']}")
    if wd.get("chain_pending"):
        left.append("обмен пар / выплату на бирже")
    lines = ["⏳ <b>Реальная торговля выключается.</b> Новых ставок нет.",
             "Ждём: " + (", ".join(left) if left else "сверку баланса с биржей") + "."]
    if switch.get("reason"):
        lines.append("Причина: " + esc(switch["reason"]))
    if switch.get("check_error"):
        lines.append("⚠️ " + esc(switch["check_error"]))
    lines.append("Потом бот сверит баланс с биржей, пришлёт итог и включит учебные счета.")
    return lines


def live_screen(view: dict, stats: dict, health: dict, switch: dict | None = None) -> tuple[str, dict]:
    broker = view.get("broker") or {}
    daily = view.get("daily_pct") or 0
    mode = (switch or {}).get("mode", "paper")
    lines = [
        "💵 <b>Реальный счёт</b> (настоящие деньги)",
        mode_line(mode),
        "",
        "Сейчас: " + live_state_text(view),
        *wind_down_text(switch or {}),
        f"Деньги на бирже: {usd(view.get('balance'))}",
        f"Заработано ботом: {usd(stats.get('total_pnl'), sign=True)} (вложено {usd(stats.get('initial'))})",
        "",
        "Сколько бот может ставить (считается от денег на бирже сам):",
        *(["  посчитается после пополнения"] if view.get("unfunded") else [
            f"  в один рынок до {usd(view.get('window_cap'))} · во все сразу до {usd(view.get('total_cap'))}"
            f" · одна заявка {usd(view.get('clip'))}",
            "  стоп на день: " + (f"если за день потеряно {usd(view.get('daily_stop'))} — бот остановится до завтра"
                                  if daily else "выключен")]),
        "Пополнили или вывели деньги — бот увидит это и учтёт сам. Это не считается прибылью или убытком.",
        "",
        f"Заявок на бирже сейчас: {broker.get('orders', 0)} "
        f"(всего поставлено {broker.get('placed', 0)}, биржа отклонила {broker.get('rejected', 0)})",
    ]
    restrictions = view.get("restrictions") or {}
    if restrictions:
        closed = restrictions.get("closed_only")
        lines.append("Аккаунт на бирже: " + ("❌ биржа разрешает только закрывать позиции" if closed
                                            else ("✅ без ограничений" if closed is False else "ещё не проверен")))
    if broker.get("last_error"):
        lines.append("Последняя ошибка: " + esc(broker["last_error"]))
    lines += ["", "🛡 Если бот зависнет или пропадёт связь, биржа сама отменит все его заявки примерно через 10 секунд.",
              "Пока торгуют реальные деньги, учебные счета на паузе и в чат приходят сообщения только реального счёта."]
    rows = []
    if view.get("drift_stop"):
        rows.append([btn("✅ Принять баланс биржи", "lv:accept")])
    rows.append(on_off_row())
    rows.append([btn("📈 Ставки", "lv:pos:0"), btn("🛒 Покупки", "lv:buy")])
    rows.append([btn("📜 История", "lv:h:all:d:0"), btn("🤖 Что делает бот", "lv:bot")])
    rows.append([btn("⚙️ Сколько ставить", "lv:set"), btn("🧾 Проверка", "lv:hl")])
    rows.append([btn("🛑 Отменить все заявки", "lv:kill"), btn("🔄 Обновить", "lv")])
    return "\n".join(lines), kb(*rows, BACK)


LIVE_SETTING_KEYS = ("live_window_pct", "live_total_pct", "live_daily_loss_pct")
LIVE_SETTING_LABEL = {
    "live_window_pct": ("Сколько можно поставить в один рынок, % от денег",
                        "Например, 3.2% от $300 = $9.60. Меньше $10 бот не ставит (это минимум биржи), больше 25% нельзя."),
    "live_total_pct": ("Сколько можно держать во всех ставках сразу, % от денег",
                       "Остальные деньги лежат свободно и не рискуют. Больше 80% нельзя."),
    "live_daily_loss_pct": ("Стоп на день, % от денег",
                            "Если за день (по UTC) потеряно больше этой доли — бот сам остановится до завтра. 0 — без стопа."),
}


def live_settings(view: dict) -> tuple[str, dict]:
    cap = view.get("cap") or 0
    daily = view.get("daily_pct") or 0
    lines = [
        "⚙️ <b>Сколько ставит реальный счёт</b> (настоящие деньги)",
        "",
        f"Деньги бота: {usd(view.get('base'))} — бот берёт их с биржи сам"
        + (f" (но не больше ${cap:g})" if cap else ""),
        f"🏷 В один рынок: {view.get('window_pct'):g}% → до {usd(view.get('window_cap'))}",
        f"📊 Во всех ставках сразу: {view.get('total_pct'):g}% → до {usd(view.get('total_cap'))}",
        f"💵 Одна заявка: {usd(view.get('clip'))}",
        "🛑 Стоп на день: " + (f"{daily:g}% → если потеряно {usd(view.get('daily_stop'))}, бот остановится до завтра"
                              if daily else "выключен"),
        "",
        "Доли такие же, как у учебных счетов. Суммы пересчитываются сами, когда вы пополняете "
        "или выводите деньги и когда бот зарабатывает или теряет. "
        f"Торговля начинается, если на бирже есть хотя бы {usd(view.get('min_capital'))}.",
        "Чтобы изменить — нажмите кнопку и отправьте число.",
    ]
    return "\n".join(lines), kb(
        [btn("🏷 В один рынок, %", "lv:si:live_window_pct"), btn("📊 Во всех сразу, %", "lv:si:live_total_pct")],
        [btn("🛑 Стоп на день, %", "lv:si:live_daily_loss_pct")],
        [btn("⬅️ Реальный счёт", "lv")],
        BACK,
    )


def live_restart_notice(view: dict) -> tuple[str, dict]:
    text = ("💵 <b>Бот перезапустился.</b>\n\nДо перезапуска реальные деньги были ВКЛЮЧЕНЫ. "
            "Для безопасности после перезапуска они всегда выключены — включите снова, если нужно. "
            "Уже купленное на бирже дождётся итога рынка; после сверки баланса включатся учебные счета.\n\n"
            "Реальный счёт сейчас: " + live_state_text(view))
    rows = []
    if view.get("connected") and not view.get("error"):
        rows.append([btn("▶️ Включить реальные деньги снова", "lv:on")])
    rows.append([btn("💵 Реальный счёт", "lv")])
    return text, kb(*rows, BACK)


def help_menu() -> tuple[str, dict]:
    text = "❓ <b>Помощь</b>\n\nВыберите тему."
    rows = [[btn(title, f"hp:{key}")] for key, (title, _) in HELP_TOPICS.items()]
    return text, kb(*rows, BACK)


def help_topic(key: str) -> tuple[str, dict]:
    title, lines = HELP_TOPICS.get(key, HELP_TOPICS["buttons"])
    return f"❓ <b>{title}</b>\n\n" + "\n".join(lines), kb([btn("⬅️ Темы", "help")], BACK)


# ---- maker strategy screens ----------------------------------------------------

SHORT_STATUS = {
    "ok": "🟢 работает",
    "waiting": "🟢 работает, ждёт рынок",
    "warning": "🟠 работает, есть предупреждение",
    "error": "🔴 ошибка — откройте «🧾 Проверка»",
    "paused": "⏸ пауза — новых ставок нет",
}


def live_short(view: dict) -> str:
    """One line about the real account for the main screen."""
    if view.get("trading"):
        return "🟢 торгует настоящими деньгами"
    if view.get("unfunded"):
        return (f"ждёт пополнения (на бирже {usd(view.get('balance'))}, "
                f"нужно от {usd(view.get('min_capital') or 25)})")
    if view.get("error"):
        return "🔴 остановлен — подробности в «💵 Реальный счёт»"
    if not view.get("connected"):
        return "не подключён к бирже"
    return "выключен (включается только вами)"


def buys(rows: list[dict]) -> tuple[str, dict]:
    """Bought per market, one short line each."""
    lines = ["🛒 <b>Покупки</b> · последние рынки (время UTC)", ""]
    for m in rows:
        end = time.strftime("%H:%M", time.gmtime(m["end"])) if m.get("end") else "?"
        parts = [f"до {end}"]
        if m.get("Up"):
            parts.append(f"Вверх {shares_txt(m['Up'])} шт")
        if m.get("Down"):
            parts.append(f"Вниз {shares_txt(m['Down'])} шт")
        parts.append(f"{usd(m['spent'])}")
        result = m.get("result")
        if result is None:
            parts.append("⏳ идёт")
        else:
            won = dec(result) or 0
            parts.append(("✅ " if won > 0 else "🔻 " if won < 0 else "➖ ") + usd(result, sign=True))
        lines.append(" · ".join(parts))
    if not rows:
        lines.append("Пока ничего не куплено.")
    else:
        lines += ["", "Вверх/Вниз — сколько акций куплено, $ — сколько потрачено, в конце — итог рынка."]
    return "\n".join(lines), kb([btn("🔄 Обновить", "buy")], BACK)


def live_main_menu(view: dict, stats: dict, switch: dict, twin: dict | None = None,
                   paper: dict | None = None) -> tuple[str, dict]:
    """Main screen while real money trades (or is winding down)."""
    stopping = switch.get("mode") == "stopping"
    approx = "" if stats.get("valuation_complete") else " ≈"
    head = ("Новых ставок нет, ждём итогов купленного." if stopping
            else ("🟢 торгует" if view.get("trading")
                  else ("🔴 <b>Реальная торговля остановлена</b> — " + esc(view["error"]) if view.get("error")
                        else "🛑 <b>Стоп на день</b> — новые ставки завтра (UTC), купленное ждёт итога")))
    lines = [
        "🤖 <b>PolyBot</b>",
        mode_line(switch.get("mode", "live")),
        head,
        "",
        "💵 <b>Реальный счёт</b>",
        f"💰 На бирже: <b>{usd(view.get('balance'))}</b> · в работе у бота {usd(stats.get('equity'))}{approx}",
        f"📈 Прибыль: <b>{usd(stats.get('total_pnl'), sign=True)}</b> · сегодня {usd(stats.get('day_pnl'), sign=True)}{approx}",
    ]
    if stopping:
        lines += [""] + wind_down_text(switch)[1:]
    lines += ["", "Учебные счета на паузе, пока работает реальный. В чат приходят сообщения только реального счёта."]
    if paper is not None:
        lines.append(f"💼 Обычный: {usd(paper.get('total_pnl'), sign=True)}"
                     + (f" · 🛡 Осторожный: {usd(twin.get('total_pnl'), sign=True)}" if twin is not None else ""))
    return "\n".join(lines), kb(
        on_off_row(),
        *([[btn("🔄 Обновить", "m")]] if stopping else []),
        [btn("📈 Ставки сейчас", "lv:pos:0"), btn("🛒 Покупки", "lv:buy")],
        [btn("📜 История", "lv:h:all:d:0"), btn("🤖 Что делает бот", "lv:bot")],
        [btn("⚙️ Сколько ставить", "lv:set"), btn("🧾 Проверка", "lv:hl")],
        [btn("💵 Реальный счёт", "lv"), btn("❓ Помощь", "help")],
        [btn("💼 Обычный счёт", "pf")] + ([btn("🛡 Осторожный счёт", "tw")] if twin is not None else []),
    )


def maker_main_menu(health: dict, stats: dict, twin: dict | None = None,
                    live: dict | None = None) -> tuple[str, dict]:
    live_on = bool(live and live.get("trading"))
    approx = "" if stats.get("valuation_complete") else " ≈"
    lines = [
        f"🤖 <b>PolyBot</b> · {SHORT_STATUS.get(health.get('status', ''), '❔')}",
        (mode_line("live") if live_on else mode_line("paper")),
        *([] if live_on else ["Учебные деньги виртуальные — настоящие не тратятся."]),
        "",
        ("💵 <b>Реальный счёт</b>" if live_on else "💼 <b>Обычный счёт</b>"),
        f"💰 На счёте: <b>{usd(stats.get('equity'))}</b>{approx} (старт {usd(stats.get('initial'))})",
        f"📈 Прибыль: <b>{usd(stats.get('total_pnl'), sign=True)}</b> ({pct(stats.get('return_pct'))})"
        f" · сегодня {usd(stats.get('day_pnl'), sign=True)}",
    ]
    if twin is not None:
        lines.append(f"🛡 Осторожный счёт: {usd(twin.get('total_pnl'), sign=True)} ({pct(twin.get('return_pct'))})")
    if live is not None:
        lines.append("💵 Реальный счёт: " + live_short(live))
    if not stats.get("accounting_ok", True):
        lines.append("🔴 Деньги в учёте не сходятся — откройте «🧾 Проверка».")
    if approx:
        lines.append("≈ — часть рынков ещё идёт, сумма по текущим ценам")
    # The mode switch is always on the screen; if real trading cannot start
    # yet, the next screen says why.
    keyboard = kb(
        on_off_row(),
        [btn("📊 Итоги" if live_on else "💼 Обычный счёт", "pf")]
        + ([btn("🛡 Осторожный счёт", "tw")] if twin is not None else []),
        [btn("📈 Ставки сейчас", "pos:0"), btn("🛒 Покупки", "buy")],
        [btn("📜 История", "h:all:d:0"), btn("🤖 Что делает бот", "bot")],
        [btn("⚙️ Настройки", "set"), btn("🧾 Проверка", "hl")],
        ([btn("💵 Реальный счёт", "lv")] if live is not None else []) + [btn("❓ Помощь", "help")],
    )
    return "\n".join(lines), keyboard


def maker_status(health: dict, info: dict) -> tuple[str, dict]:
    status = health.get("status", "")
    markets = info.get("markets_live") or []
    orders = info.get("orders") or []
    lines = [
        "🤖 <b>Что делает бот</b>",
        "",
        f"Состояние: {STATUS.get(status, status)}",
        f"Торгует: {', '.join(info.get('assets') or [])}, рынки на "
        + ", ".join(TF.get(t, t) for t in info.get("timeframes") or []),
        "",
        f"Открытых рынков сейчас: {len(markets)}",
    ]
    fair = info.get("fair") or {}
    for slug in markets[:4]:
        p = fair.get(slug)
        model = (f" — бот считает: вырастет {p * 100:.0f}%, упадёт {(1 - p) * 100:.0f}%" if p is not None
                 else (" — нет цены BTC, бот пока не ставит" if info.get("spot") is not None else ""))
        lines.append(f"  • {market_name(slug)}{model}")
    spot = info.get("spot")
    if spot is not None:
        if spot.get("healthy"):
            lines.append(f"Цена BTC: ${spot.get('price') or 0:,.0f} (с биржи Binance, обновлена {spot.get('lag_ms') or 0:.0f} мс назад).")
            lines.append(f"Бот покупает, только если цена хотя бы на {float(info.get('min_edge') or 0) * 100:g}¢ "
                         "ниже его оценки.")
        else:
            lines.append("⚠️ Нет свежей цены BTC — бот не делает новых ставок, пока цена не появится.")
    lines.append(f"\nЖдут продавца (заявки на покупку): {len(orders)} на {usd(info.get('locked_resting'))}")
    for order in orders[:8]:
        where = f" · {market_name(order['slug'])}" if order.get("slug") else ""
        lines.append(f"  • купить «{outcome_ru(order['outcome'])}» по {dec(order['price']) * 100:.0f}¢"
                     f" × {dec(order['remaining']):.1f} шт{where}")
    if (dec(info.get("locked_cancelled")) or 0) > 0:
        lines.append(f"Ещё {usd(info.get('locked_cancelled'))} отложено под только что отменённые заявки — "
                     "вернётся в течение минуты.")
    lines += [
        "",
        "За последние 24 часа:",
        f"  покупок {info.get('fills_24h', 0)} · пар обменяно на $1: {info.get('merges_24h', 0)}"
        f" · закрыто рынков {info.get('results_24h', 0)}",
        f"Последняя покупка: {ago(info.get('last_fill_at'))}",
    ]
    if info.get("halt_reason"):
        lines.append(f"⚠️ Сработал стоп по убыткам ({esc(info['halt_reason'])}) — новые ставки только завтра (UTC).")
    toggle = btn("▶️ Продолжить", "resume") if status == "paused" else btn("⏸ Пауза", "pause")
    return "\n".join(lines), kb([toggle, btn("🔄 Обновить", "bot")], [btn("🧾 Проверка", "hl")], BACK)


MAKER_FILTERS = [("all", "Все"), ("fill", "🛒 Покупки"), ("merge", "🔁 Обмены"), ("result", "🏁 Итоги")]


def maker_history(rows: list[dict], total: int, kind: str, period: str, page: int, per_page: int) -> tuple[str, dict]:
    title = {"all": "всё", "fill": "покупки", "merge": "обмен пар на $1", "result": "итоги рынков"}.get(kind, "")
    lines = [f"📜 <b>История</b> · {dict(HIST_PERIODS).get(period, '')} · {title} ({total})", ""]
    if not rows:
        lines.append("За этот период ничего нет.")
    for row in rows:
        stamp = time.strftime("%d.%m %H:%M", time.gmtime(float(row.get("ts") or 0)))
        name = market_name(row.get("slug", ""))
        if row["kind"] == "fill":
            lines.append(f"🛒 {stamp} купили «{outcome_ru(row.get('outcome'))}» · {name}\n"
                         f"   {dec(row.get('shares')) or 0:.2f} шт по {(dec(row.get('price')) or 0) * 100:.0f}¢ = {usd(row.get('amount'))}")
        elif row["kind"] == "merge":
            lines.append(f"🔁 {stamp} обменяли пары «Вверх+Вниз» на $1 · {name}\n"
                         f"   {dec(row.get('shares')) or 0:.2f} пар → {usd(row.get('amount'))}, заработано {usd(row.get('pnl'), sign=True)}")
        else:
            winner = str(row.get("winner") or "")
            label = "закрыт до итога" if winner in ("FLAT", "MERGE") else f"победил «{outcome_ru(winner)}»"
            pnl = dec(row.get("pnl")) or 0
            icon = "✅" if pnl > 0 else ("➖" if pnl == 0 else "🔻")
            lines.append(f"{icon} {stamp} итог · {name}: {label}\n"
                         f"   за этот рынок {usd(row.get('pnl'), sign=True)} (вернулось {usd(row.get('amount'))})")
    filters = [btn(("•" if k == kind else "") + label, f"h:{k}:{period}:0") for k, label in MAKER_FILTERS]
    periods = [btn(("•" if p == period else "") + label, f"h:{kind}:{p}:0") for p, label in HIST_PERIODS]
    nav = []
    if page > 0:
        nav.append(btn("◀️ Новее", f"h:{kind}:{period}:{page - 1}"))
    if (page + 1) * per_page < total:
        nav.append(btn("Старее ▶️", f"h:{kind}:{period}:{page + 1}"))
    return "\n".join(lines)[:3900], kb(filters[:2], filters[2:], periods, nav, BACK)


def strategy(lines_in: list[str], model_report: list[dict] | None = None) -> tuple[str, dict]:
    lines = ["🧠 <b>Как бот зарабатывает</b>", ""] + [f"• {esc(x)}" for x in lines_in] + [
        "",
        "<b>Откуда прибыль, коротко:</b>",
        "1) Купил «Вверх» и «Вниз» вместе дешевле $1 — обменял пару на $1, разница наша при любом исходе.",
        "2) Купил одну сторону дёшево и она победила — каждая акция приносит $1. Если проиграла — $0.",
        "Поэтому минусовые рынки бывают часто, но удачные обычно крупнее.",
    ]
    if model_report is not None:
        lines += ["", "<b>Проверка оценки бота</b> (закрытые рынки):"]
        if not any(r["fills"] for r in model_report):
            lines.append("  пока нет закрытых рынков")
        for r in model_report:
            if not r["fills"]:
                continue
            pct_ = 100 * r["pnl"] / r["spent"] if r["spent"] else 0.0
            lines.append(f"  купил {r['bucket']}: потрачено {usd(r['spent'])}, итог {usd(r['pnl'], sign=True)} "
                         f"({pct_:+.1f}%), покупок {r['fills']}")
        lines.append("Если оценка бота верна, покупки сильно дешевле неё должны давать лучший итог.")
    return "\n".join(lines), kb([btn("📜 История", "h:all:d:0"), btn("⚙️ Настройки", "set")], BACK)


MAKER_SETTING_LABEL = {
    "order_clip_usd": ("Размер одной заявки, $", "Сколько долларов в одной заявке на покупку."),
    "max_window_risk_usd": ("Сколько можно поставить в один рынок, $", "Максимум денег в одном 5-минутном рынке."),
    "max_total_exposure_usd": ("Сколько можно держать во всех ставках сразу, $", "Максимум денег во всех рынках вместе (с заявками)."),
    "max_daily_loss_usd": ("Стоп на день, $", "Если за день (UTC) потеряно больше — бот сам остановится до завтра. 0 — без стопа."),
    "max_consecutive_losses": ("Стоп после серии проигрышей", "Пауза после стольких проигранных рынков подряд. 0 — выключено."),
}


def maker_settings(cfg: dict, timeframes_all: list[str]) -> tuple[str, dict]:
    tf_row = [btn(("✅ " if t in cfg["enabled_timeframes"] else "▫️ ") + TF.get(t, t), f"tf:{t}") for t in timeframes_all]
    if cfg.get("auto_limits"):
        daily = cfg.get("live_daily_loss_pct") or 0
        lines = [
            "⚙️ <b>Настройки</b>",
            "",
            "Сколько бот может ставить — доля от денег на счёте. Суммы пересчитываются сами:",
            f"🏷 В один рынок: {cfg['live_window_pct']:g}% → до ${cfg['max_window_risk_usd']:g} "
            "(меньше $10 нельзя — это минимум биржи)",
            f"📊 Во всех ставках сразу: {cfg['live_total_pct']:g}% → до ${cfg['max_total_exposure_usd']:g}",
            f"💵 Одна заявка: ${cfg['order_clip_usd']:g} (по {cfg.get('rung_shares', 5):g} акций)",
            "🛑 Стоп на день: " + (f"{daily:g}% → если потеряно ${cfg['max_daily_loss_usd']:g}, бот остановится до завтра"
                                  if daily else "выключен"),
            f"🎯 Осторожность: покупает, только если цена хотя бы на {cfg.get('maker_min_edge', 0) * 100:g}¢ ниже его оценки",
            f"⏱ Рынки: {', '.join(TF.get(t, t) for t in cfg['enabled_timeframes'])} · {', '.join(cfg['enabled_assets'])}",
            "",
            "Чтобы изменить — нажмите кнопку и отправьте число. Бот спросит подтверждение.",
        ]
        return "\n".join(lines), kb(
            [btn("🏷 В один рынок, %", "si:live_window_pct"), btn("📊 Во всех сразу, %", "si:live_total_pct")],
            [btn("🛑 Стоп на день, %", "si:live_daily_loss_pct"), btn("💰 Добавить/снять деньги", "si:capital")],
            tf_row[:3], tf_row[3:],
            BACK,
        )
    lines = [
        "⚙️ <b>Настройки</b>",
        "",
        f"💵 Одна заявка: ${cfg['order_clip_usd']:g}",
        f"🏷 В один рынок: до ${cfg['max_window_risk_usd']:g}",
        f"📊 Во всех ставках сразу: до ${cfg['max_total_exposure_usd']:g}",
        f"🛑 Стоп на день: {('$' + format(cfg['max_daily_loss_usd'], 'g')) if cfg['max_daily_loss_usd'] else 'выключен'}",
        f"🔻 Стоп после серии проигрышей: {cfg['max_consecutive_losses'] or 'выключен'}",
        f"⏱ Рынки: {', '.join(TF.get(t, t) for t in cfg['enabled_timeframes'])} · {', '.join(cfg['enabled_assets'])}",
        "",
        "Чтобы изменить — нажмите кнопку и отправьте число. Изменения сохраняются после перезапуска.",
    ]
    return "\n".join(lines), kb(
        [btn("💵 Заявка", "si:order_clip_usd"), btn("🏷 В один рынок", "si:max_window_risk_usd")],
        [btn("📊 Во всех сразу", "si:max_total_exposure_usd"), btn("🛑 Стоп на день", "si:max_daily_loss_usd")],
        [btn("🔻 Серия проигрышей", "si:max_consecutive_losses"), btn("💰 Добавить/снять деньги", "si:capital")],
        tf_row[:3], tf_row[3:],
        BACK,
    )


MAKER_HELP = {
    "start": ("С чего начать", [
        "Ничего нажимать не нужно — бот торгует сам.",
        "Главный экран: сколько денег на счёте, прибыль за всё время и за сегодня.",
        "В чат бот пишет сам:",
        "🛒 что купил — сторону, количество и цену, и что теперь есть в этом рынке;",
        "✅/🔻 итог каждого рынка (раз в 5 минут) и сумму на счёте после него;",
        "⏸/▶️/🛑 паузу, запуск и остановку по убыткам.",
        "Рынки в минус — это нормально: смотрите на общую прибыль на главном экране.",
        "Остановить бота: «🤖 Что делает бот» → «⏸ Пауза».",
    ]),
    "buttons": ("Что делают кнопки", [
        "📈 Ставки сейчас — что куплено в идущих рынках и сколько это даёт сейчас (обновляется само).",
        "📜 История — покупки 🛒, обмены пар на $1 🔁 и итоги рынков 🏁.",
        "🛒 Покупки — сколько куплено в каждом рынке, за сколько и чем он закончился.",
        "💼 Обычный счёт — прибыль, рынки в плюс и в минус, где сейчас деньги.",
        "🛡 Осторожный счёт — то же для второго учебного счёта, который считает строже.",
        "🤖 Что делает бот — открытые рынки, оценка бота, заявки; пауза и запуск.",
        "⚙️ Настройки — сколько бот может ставить и стоп на день.",
        "🧾 Проверка — всё ли работает и сходятся ли деньги.",
        "▶️/⏹ — переключение учебных и реальных денег (реальные — только с подтверждением). "
        "Пока торгуют реальные, учебные на паузе. При выключении реальных бот дожидается итогов "
        "всех купленных рынков, сверяет баланс с биржей и только потом включает учебные.",
        "💵 Реальный счёт — деньги на бирже и реальная торговля.",
    ]),
    "how": ("Как работает бот", [
        "1. Каждые 5 минут на Polymarket открывается рынок: «BTC через 5 минут будет выше или ниже?»",
        "2. Можно купить акцию «Вверх» или «Вниз». Победившая акция приносит $1, проигравшая — $0.",
        "3. Бот смотрит живую цену BTC и сам оценивает шансы, например «вырастет 60%».",
        "4. Он ставит заявки на покупку дешевле своей оценки и ждёт, пока кто-то продаст по его цене. "
        "За такие заявки биржа комиссию не берёт.",
        "5. Если удалось купить и «Вверх», и «Вниз» вместе дешевле $1 — пара сразу меняется на $1, разница — прибыль.",
        "6. Что осталось без пары — ждёт итога рынка: выиграло или проиграло.",
    ]),
    "terms": ("Словарь", [
        "Учебные деньги (PAPER) — виртуальные: всё как по-настоящему, но без реальных денег.",
        "Реальные деньги (LIVE) — настоящие деньги на бирже Polymarket.",
        "Акция — ставка на исход. Победила — $1, проиграла — $0.",
        "Заявка — «куплю по такой-то цене». Деньги под неё отложены, пока не найдётся продавец или заявку не отменят.",
        "Обмен пары (MERGE) — «Вверх» + «Вниз» вместе всегда стоят $1, биржа меняет их на $1.",
        "Итог рынка — какая сторона победила, когда 5 минут прошли.",
        "«Зафиксировано» — прибыль закрытых рынков и обменов пар; «в идущих рынках» — оценка по текущим ценам.",
        "Осторожный счёт — второй учебный счёт: засчитывает покупку, только если сделка прошла ровно по нашей цене. "
        "С настоящими деньгами результат, скорее всего, между ним и обычным.",
        "Падение от максимума (просадка) — насколько счёт опустился от своей лучшей суммы.",
        "≈ — сумма примерная: часть рынков ещё не закончилась.",
    ]),
    "risk": ("Риски", [
        "Бывают рынки и даже дни в минус: если купленная сторона проиграла.",
        "Учебный счёт только моделирует, купили бы мы на самом деле. С настоящими деньгами "
        "результат может быть хуже, поэтому есть осторожный счёт.",
        "Стоп на день останавливает новые ставки до следующего дня (UTC).",
        "Реальные деньги включаются только вами, кнопкой и подтверждением. После перезапуска бота они всегда выключены.",
    ]),
}


def maker_help_menu() -> tuple[str, dict]:
    rows = [[btn(title, f"hp:{key}")] for key, (title, _) in MAKER_HELP.items()]
    rows.insert(2, [btn("🧠 Правила бота и проверка его оценки", "strat")])
    return "❓ <b>Помощь</b>\n\nВыберите тему.", kb(*rows, BACK)


def maker_help_topic(key: str) -> tuple[str, dict]:
    title, lines = MAKER_HELP.get(key, MAKER_HELP["buttons"])
    return f"❓ <b>{title}</b>\n\n" + "\n".join(lines), kb([btn("⬅️ Темы", "help")], BACK)
