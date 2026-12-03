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
    "waiting": "🟡 Ожидает события",
    "warning": "🟠 Есть предупреждение",
    "error": "🔴 Ошибка",
    "paused": "⏸ На паузе",
}
COMPONENT_ICON = {"ok": "🟢", "waiting": "🟡", "warning": "🟠", "error": "🔴", "idle": "⚪"}
COMPONENT_NAME = {
    "live": "Реальный счёт",
    "bot": "Бот",
    "data_api": "Лента сделок кошелька",
    "activity": "Лента MERGE/REDEEM",
    "order_book": "Стакан цен (CLOB)",
    "database": "База данных",
    "accounting": "Сверка баланса",
    "queue": "Очередь событий",
    "valuation": "Оценка позиций",
    "settlement": "Итоги рынков",
    "stream": "WebSocket стакана",
    "disk": "Диск",
    "tape": "Лента сделок рынка",
    "quoting": "Заявки",
    "risk": "Стоп риска",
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


def maker_portfolio(stats: dict, capital: dict) -> tuple[str, dict]:
    estimate = not stats.get("valuation_complete")
    dd = stats.get("drawdown") or {}
    lines = [
        "📊 <b>Мой портфель</b>",
        "",
        f"Общий капитал: <b>{usd(stats.get('equity'))}</b>" + (" ≈" if estimate else ""),
        f"Стартовый капитал: {usd(stats.get('initial'))}",
        "",
        f"💵 Свободные деньги: {usd(capital.get('cash'))}",
        f"🔒 Стоит в заявках: {usd(capital.get('locked_in_orders'))}"
        "  (деньги под выставленные заявки, вернутся при отмене)",
        f"📦 В купленных акциях: {usd(capital.get('positions_value'))}"
        f" (позиций: {capital.get('positions_count', 0)}, куплено за {usd(capital.get('positions_cost'))})",
        f"✅ Можно ещё поставить в заявки: {usd(capital.get('available_for_new'))}"
        f" (лимит всех позиций {usd(capital.get('total_cap'))}, на рынок {usd(capital.get('window_cap'))})",
        "",
        f"Сегодня: {usd(stats.get('day_pnl'), sign=True)}" + (" ≈" if estimate else ""),
        f"Общий итог: {usd(stats.get('total_pnl'), sign=True)} ({pct(stats.get('return_pct'))})",
        f"  • зафиксировано (слияния и итоги рынков): {usd(stats.get('realized'), sign=True)}",
        f"  • ещё не зафиксировано (оценка открытых акций): {usd(stats.get('unrealized'), sign=True)}",
        f"Просадка: сейчас {pct(-(dd.get('current_pct') or 0))}, максимум {pct(-(dd.get('max_pct') or 0))}",
        "",
        "Капитал = свободные деньги + заявки + оценка купленных акций по текущей цене покупателя.",
    ]
    if estimate:
        lines.append("≈ Для части акций нет свежей цены (рынок закрылся и ждёт итога) — оценка по последней цене.")
    return "\n".join(lines), kb([btn("📈 Позиции", "pos:0"), btn("💰 Статистика", "st")], [btn("🔄 Обновить", "pf")], BACK)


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
        return ("рынок закрыт, ждём официального итога"
                + (f" · по последней цене ≈ {usd(estimate, sign=True)}" if estimate is not None else ""))
    return f"≈ {usd(estimate, sign=True)} (по последней цене)" if estimate is not None else "≈ нет цены"


def positions(rows: list[dict], page: int, per_page: int = 6) -> tuple[str, dict]:
    if not rows:
        return "📈 <b>Открытые позиции</b>\n\nОткрытых позиций нет.", kb(BACK)
    pages = max(1, (len(rows) + per_page - 1) // per_page)
    page = max(0, min(page, pages - 1))
    chunk = rows[page * per_page:(page + 1) * per_page]
    lines = [f"📈 <b>Открытые позиции</b> ({len(rows)}), стр. {page + 1}/{pages}", ""]
    buttons = []
    for offset, row in enumerate(chunk):
        index = page * per_page + offset
        mark = "" if row.get("mark_source") == "best_bid" else " ≈"
        lines.append(
            f"<b>{index + 1}. {market_name(row['slug'])} · {outcome_ru(row['outcome'])}</b>\n"
            f"   {dec(row['shares']):.2f} шт · вход {dec(row['avg_price']):.3f} · сейчас {dec(row['mark']):.3f}{mark}\n"
            f"   результат: {_pnl_text(row)}"
        )
        buttons.append(btn(f"🔎 {index + 1}", f"pd:{index}"))
    nav = []
    if page > 0:
        nav.append(btn("◀️", f"pos:{page - 1}"))
    if page < pages - 1:
        nav.append(btn("▶️", f"pos:{page + 1}"))
    return "\n".join(lines), kb(buttons[:3], buttons[3:6], nav, [btn("🔄 Обновить", f"pos:{page}")], BACK)


def position_detail(row: dict | None, index: int) -> tuple[str, dict]:
    if row is None:
        return "Позиция уже закрыта.", kb([btn("⬅️ К позициям", "pos:0")], BACK)
    shares = dec(row["shares"]) or Decimal(0)
    cost = (dec(row["cost"]) or Decimal(0)) + (dec(row["fees"]) or Decimal(0))
    source = {"best_bid": "свежая цена покупателя", "cached_bid": "последняя известная цена",
              "entry_fallback": "цена входа (свежей цены нет)"}.get(row.get("mark_source"), "")
    lines = [
        f"🔎 <b>{market_name(row['slug'])}</b>",
        f"Ставка: {outcome_ru(row['outcome'])}",
        "",
        f"Количество: {shares:.4f} акций",
        f"Средняя цена входа: {dec(row['avg_price']):.4f}",
        f"Вложено с комиссией: {usd(cost)}",
        f"Текущая цена: {dec(row['mark']):.4f} ({source}"
        + (f", {row['mark_age_s']:.0f} с назад" if row.get("mark_age_s") is not None else "") + ")",
        f"Текущая оценка: {usd(row['value'])}",
        f"Прибыль/убыток: {_pnl_text(row)}",
        "",
        "Если рынок закроется в пользу этой ставки, каждая акция принесёт $1, иначе $0.",
        f"<code>{esc(row['slug'])}</code>",
    ]
    return "\n".join(lines), kb([btn("⬅️ К позициям", "pos:0"), btn("🔄", f"pd:{index}")], BACK)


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
    lines = [
        "💰 <b>Статистика</b>",
        "",
        f"Реализованная прибыль: {usd(stats.get('realized'), sign=True)}",
        f"Нереализованная: {usd(stats.get('unrealized'), sign=True)}"
        + ("" if stats.get("valuation_complete") else " ≈"),
        f"Комиссии: {usd(stats.get('fees'))}",
        f"Итог: {usd(stats.get('total_pnl'), sign=True)} · доходность {pct(stats.get('return_pct'))}",
        f"Максимальная просадка: {usd(dd.get('max_usd'))} ({pct(-(dd.get('max_pct') or 0))})",
    ]
    if stats.get("return_on_turnover_pct") is not None:
        lines.append(f"Доходность на оборот: {pct(stats.get('return_on_turnover_pct'))} "
                     f"(зафиксировано / потрачено на покупки {usd(stats.get('turnover'))}; "
                     "у реальных кошельков-мейкеров обычно около +1%)")
    lines += [
        "",
        f"Закрытых рынков: {stats.get('markets', 0)} · в плюс {stats.get('wins', 0)} · в минус {stats.get('losses', 0)}",
        f"Доля прибыльных (win rate): {stats.get('win_rate_pct', 0)}%",
        f"Средняя прибыль: {usd(avg.get('avg_win'), sign=True)} · средний убыток: {usd(avg.get('avg_loss'), sign=True)}",
    ]
    breakdown = stats.get("breakdown") or []
    if breakdown:
        lines.append("\nПо рынкам:")
        for row in breakdown[:6]:
            asset, _, tf = str(row["bucket"]).partition(" ")
            lines.append(f"  {asset} {TF.get(tf, tf)}: {row['markets']} рынков, в плюс {row['wins']}, итог {usd(row['pnl'], sign=True)}")
    outcomes = stats.get("by_outcome") or {}
    if outcomes:
        lines.append("\nПо направлениям (с начала журнала):")
        for name, value in sorted(outcomes.items()):
            label = "Слияние пар" if name == "MERGE" else outcome_ru(name)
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
    "capital": ("Виртуальный капитал", "Пополнить (+500) или вывести (−500) виртуальные деньги. Прибыль не меняется."),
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
    lines = [f"🧾 <b>Здоровье системы</b>: {STATUS.get(h.get('status', ''), h.get('status', ''))}", ""]
    for comp in h.get("components") or []:
        lines.append(f"{COMPONENT_ICON.get(comp['status'], '•')} {COMPONENT_NAME.get(comp['name'], comp['name'])}: {esc(comp['text'])}")
    if accounting:
        lines.append(
            f"\nСверка учёта: {'✅ сходится' if accounting.get('ok') else '❌ расхождение'}"
            f" · записей журнала {accounting.get('journal_entries', 0)}"
            f" · проверено {ago(accounting.get('checked_at'))}"
        )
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
        commit = latency.get("commit_ms") or {}
        if commit.get("p50") is not None:
            lines.append(f"  запись в базу: {commit['p50']:.1f} / {commit['p95']:.1f} мс")
    lines.append(f"\nПоследняя проверка: {time.strftime('%H:%M:%S', time.gmtime(h.get('checked_at') or time.time()))} UTC"
                 f" · работает {float(h.get('uptime_s') or 0) / 3600:.1f} ч")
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
        out.append(f"    {r['bucket']}: {usd(r['spent'])} → {usd(r['pnl'], sign=True)} ({p:+.1f}%)")
    return out or ["    пока нет закрытых рынков"]


def twin_compare(main_stats: dict, main_health: dict, twin_stats: dict, twin_health: dict,
                 main_report: list[dict] | None = None, twin_report: list[dict] | None = None) -> tuple[str, dict]:
    lines = ["⚖️ <b>Оптимистично / осторожно</b> (оба счёта виртуальные)", ""]
    lines += _account_lines("📈 Основной учёт", main_stats, main_health)
    lines += ["  Проверка модели:"] + _edge_lines(main_report)
    lines.append("")
    lines += _account_lines("🛡 Осторожный учёт", twin_stats, twin_health)
    lines += ["  Проверка модели:"] + _edge_lines(twin_report)
    lines += [
        "",
        "Одна стратегия, одни рынки, одна модель. Разница только в бумажных исполнениях:",
        "• основной — заявка может стоять на 1¢ лучше лучшей цены и исполняется, когда",
        "  продавец прошёл ниже нашей цены (в настоящем стакане мы были бы первыми);",
        "• осторожный — только в очереди по текущей цене и только сделками по нашей цене.",
        "Настоящие деньги, скорее всего, окажутся между ними. Для перехода на реальные",
        "деньги нужен плюс и в осторожном учёте на сотнях рынков.",
    ]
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


def live_screen(view: dict, stats: dict, health: dict) -> tuple[str, dict]:
    broker = view.get("broker") or {}
    lines = [
        "💵 <b>Реальный счёт</b> (настоящие деньги)",
        "",
        "Состояние: " + live_state_text(view),
        f"Баланс на бирже: {usd(view.get('balance'))}",
        f"Капитал бота: {usd(stats.get('equity'))} (вложено {usd(stats.get('initial'))}) · "
        f"итог {usd(stats.get('total_pnl'), sign=True)}",
        f"Лимиты: на рынок {usd(view.get('window_cap'))}, всего {usd(view.get('total_cap'))}, "
        f"заявка {usd(view.get('clip'))}, стоп за день {usd(view.get('daily_stop'))}",
        "Баланс и лимиты бот берёт с биржи сам; пополнение и вывод учитываются автоматически "
        "(вывод — при выключенном реале).",
        f"Заявок на бирже: {broker.get('orders', 0)} · поставлено {broker.get('placed', 0)} · "
        f"отклонено {broker.get('rejected', 0)}",
        "Бумажные счета работают всегда, независимо от реального.",
    ]
    restrictions = view.get("restrictions") or {}
    if restrictions:
        closed = restrictions.get("closed_only")
        lines.append("Ограничения аккаунта: " + ("❌ только закрытие позиций" if closed
                                                 else ("✅ нет" if closed is False else "не проверено")))
    if broker.get("last_error"):
        lines.append("Последняя ошибка: " + esc(broker["last_error"]))
    lines += ["", "Если бот завис или пропала связь, биржа сама снимет все его заявки через ~10 секунд."]
    rows = []
    if view.get("drift_stop"):
        rows.append([btn("✅ Принять баланс биржи", "lv:accept")])
    if view.get("trading"):
        rows.append([btn("⏸ Выключить реал (остаётся PAPER)", "lv:off")])
    elif view.get("connected") and not view.get("error"):
        rows.append([btn("▶️ Включить торговлю", "lv:on")])
    rows.append([btn("📈 Позиции", "lv:pos:0"), btn("📜 История", "lv:h:all:d:0")])
    rows.append([btn("⚙️ Лимиты", "lv:set"), btn("🧾 Здоровье", "lv:hl")])
    rows.append([btn("🛑 Снять все заявки", "lv:kill"), btn("🔄 Обновить", "lv")])
    return "\n".join(lines), kb(*rows, BACK)


LIVE_SETTING_KEYS = ("live_window_pct", "live_total_pct", "live_daily_loss_pct")
LIVE_SETTING_LABEL = {
    "live_window_pct": ("Лимит на один рынок, % капитала",
                        "Какая доля денег на бирже может быть в одном рынке. Не меньше $10 (минимальная заявка биржи), не больше 25%."),
    "live_total_pct": ("Лимит всех позиций, % капитала",
                       "Какая доля денег может быть занята во всех рынках вместе. Не больше 80%."),
    "live_daily_loss_pct": ("Стоп дневного убытка, % капитала",
                            "Если за день (UTC) убыток больше этой доли — новые заявки не ставятся до завтра. 0 — выключено."),
}


def live_settings(view: dict) -> tuple[str, dict]:
    cap = view.get("cap") or 0
    daily = view.get("daily_pct") or 0
    lines = [
        "⚙️ <b>Лимиты реального счёта</b> (настоящие деньги)",
        "",
        f"Капитал бота: {usd(view.get('base'))} — берётся с баланса биржи автоматически"
        + (f" (потолок LIVE_CAPITAL_USD ${cap:g})" if cap else ""),
        f"На один рынок: {view.get('window_pct'):g}% → {usd(view.get('window_cap'))}",
        f"Все позиции: {view.get('total_pct'):g}% → {usd(view.get('total_cap'))}",
        f"Размер заявки: {usd(view.get('clip'))}",
        "Стоп дневного убытка: " + (f"{daily:g}% → {usd(view.get('daily_stop'))}" if daily else "выкл"),
        "",
        "Пропорции по умолчанию — как у бумажного бота. Суммы пересчитываются сами при "
        "пополнении, выводе, прибыли и убытке. Минимум для торговли "
        f"{usd(view.get('min_capital'))}.",
    ]
    return "\n".join(lines), kb(
        [btn("🏷 На рынок, %", "lv:si:live_window_pct"), btn("📊 Все позиции, %", "lv:si:live_total_pct")],
        [btn("🛑 Дневной стоп, %", "lv:si:live_daily_loss_pct")],
        [btn("⬅️ Реальный счёт", "lv")],
        BACK,
    )


def live_restart_notice(view: dict) -> tuple[str, dict]:
    text = ("💵 <b>Бот перезапустился.</b>\n\nДо перезапуска реальная торговля была ВКЛЮЧЕНА. "
            "Для безопасности после перезапуска она всегда выключена — бумажные счета уже работают.\n\n"
            "Состояние реального счёта: " + live_state_text(view))
    rows = []
    if view.get("connected") and not view.get("error"):
        rows.append([btn("▶️ Включить реал снова", "lv:on")])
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

def maker_main_menu(health: dict, stats: dict, twin: dict | None = None,
                    live: dict | None = None) -> tuple[str, dict]:
    status = STATUS.get(health.get("status", ""), "❔ Неизвестно")
    live_on = bool(live and live.get("trading"))
    lines = [
        "🤖 <b>PolyBot — мейкер-стратегия</b>",
        "Торгует как прибыльные кошельки: заранее ставит заявки, сливает пары дешевле $1.",
        ("🟢 <b>РЕАЛЬНЫЕ ДЕНЬГИ: реальный счёт торгует.</b> Бумажные счета тоже работают."
         if live_on else "Режим: PAPER — виртуальные деньги, реальных ордеров нет."),
        "",
        f"Статус: {status}",
        f"Капитал: <b>{usd(stats.get('equity'))}</b>" + ("" if stats.get("valuation_complete") else " ≈"),
        f"Итог: {usd(stats.get('total_pnl'), sign=True)} ({pct(stats.get('return_pct'))})",
    ]
    if twin is not None:
        lines.append(f"Осторожный учёт (нижняя граница): {usd(twin.get('total_pnl'), sign=True)} "
                     f"({pct(twin.get('return_pct'))})")
    if not stats.get("accounting_ok", True):
        lines.append("🔴 Найдено расхождение в учёте — откройте «Здоровье системы».")
    # The mode switch is always the first button, whatever the account state:
    # if real trading cannot start yet, the next screen says why.
    if live_on:
        live_rows = [[btn("🔀 Режим: РЕАЛ ✅ → переключить на PAPER", "lv:off")]]
    else:
        live_rows = [[btn("🔀 Режим: PAPER → переключить на РЕАЛ", "lv:on")]]
    if live is not None:
        lines.append("💵 Реальный счёт: " + live_state_text(live))
        live_rows.append([btn("💵 Реальный счёт", "lv")])
    keyboard = kb(
        *live_rows,
        *([[btn("⚖️ Оптимистично / осторожно", "cmp")]] if twin is not None else []),
        [btn("📊 Мой портфель", "pf"), btn("🤖 Работа бота", "bot")],
        [btn("📈 Открытые позиции", "pos:0"), btn("📜 История", "h:all:d:0")],
        [btn("💰 Статистика", "st"), btn("🧠 Стратегия", "strat")],
        [btn("⚙️ Настройки", "set"), btn("🧾 Здоровье системы", "hl")],
        [btn("❓ Помощь", "help")],
    )
    return "\n".join(lines), keyboard


def maker_status(health: dict, info: dict) -> tuple[str, dict]:
    status = health.get("status", "")
    markets = info.get("markets_live") or []
    orders = info.get("orders") or []
    lines = [
        "🤖 <b>Работа бота</b>",
        "",
        f"Статус: {STATUS.get(status, status)}",
        "Режим: PAPER (виртуальная торговля, реальных ордеров нет)",
        "Стратегия: мейкер — заявки на покупку, слияние пар дешевле $1",
        f"Рынки: {', '.join(info.get('assets') or [])} · окна "
        + ", ".join(TF.get(t, t) for t in info.get("timeframes") or []),
        "",
        f"Рынков в работе сейчас: {len(markets)}",
    ]
    fair = info.get("fair") or {}
    for slug in markets[:4]:
        p = fair.get(slug)
        model = (f" · модель: Вверх {p * 100:.0f}% / Вниз {(1 - p) * 100:.0f}%" if p is not None
                 else (" · модель: нет цены BTC, новые заявки не ставятся" if info.get("spot") is not None else ""))
        lines.append(f"  • {market_name(slug)}{model}")
    spot = info.get("spot")
    if spot is not None:
        if spot.get("healthy"):
            lines.append(f"Цена BTC: ${spot.get('price') or 0:,.0f} (Binance, задержка {spot.get('lag_ms') or 0:.0f} мс). "
                         f"Заявки только на {float(info.get('min_edge') or 0) * 100:g}¢+ дешевле оценки модели.")
        else:
            lines.append("⚠️ Нет свежей цены BTC — новые заявки не ставятся, пока поток не восстановится.")
    lines.append(f"Выставлено заявок: {len(orders)} на {usd(info.get('locked_resting'))}")
    for order in orders[:8]:
        where = f" · {market_name(order['slug'])}" if order.get("slug") else ""
        lines.append(f"  • покупка {outcome_ru(order['outcome'])} по {dec(order['price']):.2f}"
                     f" × {dec(order['remaining']):.1f}{where}")
    if (dec(info.get("locked_cancelled")) or 0) > 0:
        lines.append(f"Ещё {usd(info.get('locked_cancelled'))} удерживается за недавно снятыми заявками — "
                     "освободится в течение минуты (страховка от позднего исполнения).")
    lines += [
        "",
        "За 24 часа:",
        f"  исполнено заявок {info.get('fills_24h', 0)} · слияний пар {info.get('merges_24h', 0)}"
        f" · закрытых рынков {info.get('results_24h', 0)}",
        f"Последнее исполнение: {ago(info.get('last_fill_at'))}",
    ]
    if info.get("halt_reason"):
        lines.append(f"⚠️ Стоп риска: {esc(info['halt_reason'])} — новые заявки не ставятся до завтра (UTC).")
    toggle = btn("▶️ Запустить", "resume") if status == "paused" else btn("⏸ Пауза", "pause")
    return "\n".join(lines), kb([toggle, btn("🔄 Обновить", "bot")], [btn("🧾 Здоровье системы", "hl")], BACK)


MAKER_FILTERS = [("all", "Все"), ("fill", "🛒"), ("merge", "🔁"), ("result", "🏁")]


def maker_history(rows: list[dict], total: int, kind: str, period: str, page: int, per_page: int) -> tuple[str, dict]:
    title = {"all": "все события", "fill": "исполненные заявки", "merge": "слияния пар", "result": "итоги рынков"}.get(kind, "")
    lines = [f"📜 <b>История</b> · {dict(HIST_PERIODS).get(period, '')} · {title} ({total})", ""]
    if not rows:
        lines.append("За этот период таких событий нет.")
    for row in rows:
        stamp = time.strftime("%d.%m %H:%M", time.gmtime(float(row.get("ts") or 0)))
        name = market_name(row.get("slug", ""))
        if row["kind"] == "fill":
            lines.append(f"🛒 {stamp} покупка {outcome_ru(row.get('outcome'))} · {name}\n"
                         f"   {dec(row.get('shares')) or 0:.2f} шт × {dec(row.get('price')) or 0:.2f} = {usd(row.get('amount'))}")
        elif row["kind"] == "merge":
            lines.append(f"🔁 {stamp} слияние пар · {name}\n"
                         f"   {dec(row.get('shares')) or 0:.2f} пар → {usd(row.get('amount'))}, результат {usd(row.get('pnl'), sign=True)}")
        else:
            winner = str(row.get("winner") or "")
            label = "закрыт до итога" if winner in ("FLAT", "MERGE") else f"победил {outcome_ru(winner)}"
            icon = "✅" if (dec(row.get("pnl")) or 0) > 0 else ("➖" if (dec(row.get("pnl")) or 0) == 0 else "❌")
            lines.append(f"{icon} {stamp} итог · {name}: {label}\n"
                         f"   выплата {usd(row.get('amount'))}, итог рынка {usd(row.get('pnl'), sign=True)}")
    filters = [btn(("•" if k == kind else "") + label, f"h:{k}:{period}:0") for k, label in MAKER_FILTERS]
    periods = [btn(("•" if p == period else "") + label, f"h:{kind}:{p}:0") for p, label in HIST_PERIODS]
    nav = []
    if page > 0:
        nav.append(btn("◀️ Новее", f"h:{kind}:{period}:{page - 1}"))
    if (page + 1) * per_page < total:
        nav.append(btn("Старее ▶️", f"h:{kind}:{period}:{page + 1}"))
    return "\n".join(lines)[:3900], kb(filters, periods, nav, BACK)


def strategy(lines_in: list[str], model_report: list[dict] | None = None) -> tuple[str, dict]:
    lines = ["🧠 <b>Как работает стратегия</b>", ""] + [f"• {esc(x)}" for x in lines_in] + [
        "",
        "Откуда прибыль: покупаем только то, что дешевле оценки по живой цене BTC, без комиссии.",
        "Если куплены обе стороны в сумме дешевле $1 — разница наша при любом исходе.",
        "Если куплена одна сторона — исход решает рынок (бывают минусовые рынки).",
        "У @mo-money после покупки цена в среднем идёт в его сторону (+3–4% за 30 с) — он видит цену BTC раньше стакана.",
    ]
    if model_report is not None:
        lines += ["", "<b>Проверка модели</b> (закрытые рынки, сделка держится до итога):"]
        if not any(r["fills"] for r in model_report):
            lines.append("  пока нет закрытых рынков с оценкой модели")
        for r in model_report:
            if not r["fills"]:
                continue
            pct = 100 * r["pnl"] / r["spent"] if r["spent"] else 0.0
            lines.append(f"  {r['bucket']}: потрачено {usd(r['spent'])}, итог {usd(r['pnl'], sign=True)} ({pct:+.1f}%), сделок {r['fills']}")
        lines.append("Если модель права, чем дешевле сделки относительно оценки, тем лучше итог.")
    return "\n".join(lines), kb([btn("📜 История", "h:all:d:0"), btn("⚙️ Лимиты", "set")], BACK)


MAKER_SETTING_LABEL = {
    "order_clip_usd": ("Размер заявки, $", "Сколько долларов в одной заявке-ступени."),
    "max_window_risk_usd": ("Лимит на один рынок, $", "Максимум денег в одном 5/15-минутном рынке."),
    "max_total_exposure_usd": ("Лимит всех позиций, $", "Максимум денег во всех рынках вместе (с заявками)."),
    "max_daily_loss_usd": ("Стоп дневного убытка, $", "Если за день (UTC) убыток больше — новые заявки не ставятся до завтра. 0 — выключено (бот торгует и в минусовые дни)."),
    "max_consecutive_losses": ("Стоп серии убыточных рынков", "Пауза после стольких убыточных рынков подряд. 0 — выключено."),
}


def maker_settings(cfg: dict, timeframes_all: list[str]) -> tuple[str, dict]:
    tf_row = [btn(("✅ " if t in cfg["enabled_timeframes"] else "▫️ ") + TF.get(t, t), f"tf:{t}") for t in timeframes_all]
    if cfg.get("auto_limits"):
        daily = cfg.get("live_daily_loss_pct") or 0
        lines = [
            "⚙️ <b>Настройки мейкер-стратегии</b>",
            "",
            "Лимиты — доли капитала счёта (как у реального счёта), суммы пересчитываются сами:",
            f"На один рынок: {cfg['live_window_pct']:g}% → ${cfg['max_window_risk_usd']:g} (не меньше $10)",
            f"Все позиции: {cfg['live_total_pct']:g}% → ${cfg['max_total_exposure_usd']:g}",
            f"Размер заявки: ${cfg['order_clip_usd']:g} · ступень {cfg.get('rung_shares', 5):g} акций",
            "Стоп дневного убытка: " + (f"{daily:g}% → ${cfg['max_daily_loss_usd']:g}" if daily else "выкл"),
            f"Мин. запас к модели: {cfg.get('maker_min_edge', 0) * 100:g}¢ · докупка пары не дороже модели",
            f"Окна: {', '.join(TF.get(t, t) for t in cfg['enabled_timeframes'])}",
            f"Активы: {', '.join(cfg['enabled_assets'])}",
        ]
        return "\n".join(lines), kb(
            [btn("🏷 На рынок, %", "si:live_window_pct"), btn("📊 Все позиции, %", "si:live_total_pct")],
            [btn("🛑 Дневной стоп, %", "si:live_daily_loss_pct"), btn("💰 Капитал", "si:capital")],
            tf_row[:3], tf_row[3:],
            BACK,
        )
    lines = [
        "⚙️ <b>Настройки мейкер-стратегии</b>",
        "",
        f"Размер заявки: ${cfg['order_clip_usd']:g}",
        f"Лимит на рынок: ${cfg['max_window_risk_usd']:g}",
        f"Лимит всех позиций: ${cfg['max_total_exposure_usd']:g}",
        f"Стоп дневного убытка: {('$' + format(cfg['max_daily_loss_usd'], 'g')) if cfg['max_daily_loss_usd'] else 'выкл'}",
        f"Стоп серии убыточных рынков: {cfg['max_consecutive_losses'] or 'выкл'}",
        f"Окна: {', '.join(TF.get(t, t) for t in cfg['enabled_timeframes'])}",
        f"Активы: {', '.join(cfg['enabled_assets'])}",
        "",
        "Изменения сохраняются и действуют после перезапуска. Язык: русский.",
    ]
    return "\n".join(lines), kb(
        [btn("💵 Заявка", "si:order_clip_usd"), btn("🏷 На рынок", "si:max_window_risk_usd")],
        [btn("📊 Все позиции", "si:max_total_exposure_usd"), btn("🛑 Дневной стоп", "si:max_daily_loss_usd")],
        [btn("🔻 Серия убытков", "si:max_consecutive_losses"), btn("💰 Капитал", "si:capital")],
        tf_row[:3], tf_row[3:],
        BACK,
    )


MAKER_HELP = {
    "buttons": ("Что делают кнопки", [
        "📊 Мой портфель — сколько денег, где они, итог и просадка.",
        "🤖 Работа бота — какие рынки сейчас в работе и какие заявки стоят.",
        "📈 Открытые позиции — купленные акции и их текущая оценка.",
        "📜 История — исполненные заявки 🛒, слияния пар 🔁 и итоги рынков 🏁.",
        "💰 Статистика — прибыль, доля прибыльных рынков, просадка.",
        "🧠 Стратегия — правила, по которым бот торгует.",
        "⚙️ Настройки — размер заявки, лимиты, стопы, окна.",
        "🧾 Здоровье системы — работают ли стакан, лента, база и сверка баланса.",
    ]),
    "how": ("Как работает стратегия", [
        "1. Каждые 5 и 15 минут на Polymarket открывается рынок «BTC вверх или вниз».",
        "2. Бот ставит заявки на покупку дешевле текущей цены и ждёт продавцов.",
        "3. Заявка исполняется, только если в реальной ленте Polymarket после её постановки "
        "был продавец по этой цене (с учётом очереди перед нами).",
        "4. Когда куплены обе стороны в сумме дешевле $1 — пара сразу обменивается на $1.",
        "5. Остаток ждёт официального итога: выигравшая сторона платит $1.",
    ]),
    "terms": ("Словарь терминов", [
        "PAPER — виртуальная торговля без реальных денег.",
        "Мейкер — тот, кто заранее ставит заявку и ждёт. Комиссии не платит.",
        "Тейкер — тот, кто покупает сразу по чужой заявке и платит комиссию.",
        "Акция — ставка на исход: выиграл $1, проиграл $0.",
        "Слияние пар (MERGE) — «Вверх» + «Вниз» обмениваются на $1.",
        "Реализованная прибыль — уже зафиксированная; нереализованная — оценка открытого.",
        "Просадка — насколько капитал упал от максимума.",
    ]),
    "risk": ("Риски и ограничения", [
        "Бывают минусовые дни: если куплена одна сторона и она проиграла.",
        "Исполнение заявок — модель по публичной ленте; реальное место в очереди неизвестно.",
        "Стоп дневного убытка останавливает новые заявки до следующего дня (UTC).",
        "Реальный счёт включается только вами: «▶️ Включить реальную торговлю» + подтверждение. "
        "После перезапуска он всегда выключен.",
    ]),
}


def maker_help_menu() -> tuple[str, dict]:
    rows = [[btn(title, f"hp:{key}")] for key, (title, _) in MAKER_HELP.items()]
    return "❓ <b>Помощь</b>\n\nВыберите тему.", kb(*rows, BACK)


def maker_help_topic(key: str) -> tuple[str, dict]:
    title, lines = MAKER_HELP.get(key, MAKER_HELP["buttons"])
    return f"❓ <b>{title}</b>\n\n" + "\n".join(lines), kb([btn("⬅️ Темы", "help")], BACK)
