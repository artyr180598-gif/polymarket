"""Discovers crypto up/down windows and runs the measured maker strategy.

The loop is deliberately boring:

1. Find the current and next window for each enabled asset and timeframe.
2. Rest post-only bids from strategy.plan_quotes.
3. Apply paper fills to the portfolio (PAPER only; no live broker exists).
4. Merge a matched pair as soon as it exists. PnL equals holding both to
   resolution; cash comes back immediately.
5. After Polymarket officially resolves the market, redeem. Official means
   Gamma closed with umaResolutionStatus resolved, or the CLOB market closed
   with one winning token. A data-api "resolved" row and a Chainlink price
   are not enough. A missing official result means we wait.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import random
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Callable

import aiohttp

from .accounting import D, Portfolio, floor_to_step, shares_q, usdc
from .aggregator import Aggregator, AggBucket, allocate
from .books import maker_buy_rows, parse_levels, touch
from .config import BotConfig
from .copy_wallet import (
    CopyBook,
    copy_event_in_scope,
    event_key,
    fee_for_lifts,
    is_target_wallet,
    is_valid_wallet_address,
    scale_size,
    slippage,
    walk_book,
    wallet_of,
)
from .execution import Fill, PaperBroker, Resting
from .live_broker import LiveBroker, create_owner_client
from .fees import fallback_taker_fee_rate, fee_regime_label
from .ledger import Ledger
from .market_ws import MarketStream
from .risk import REASON_CASH, buy_budget, clip_levels, spread_of
from .wallet_profiles import WalletProfileStore
from .fair_value import fair_up as fair_up_model
from .fair_value import model_supports
from .fair_value import window_avg
from .spot_feed import SpotFeed
from .strategy import in_entry_window, plan_quotes

log = logging.getLogger(__name__)

Notify = Callable[[str], Any]
_ZERO = Decimal(0)
WINDOW_SECONDS = {"5m": 300, "15m": 900, "1h": 3600, "4h": 14400, "1d": 86400}
COPY_API_MAX_PAGES = 20
COPY_API_ATTEMPTS = 3
# Polymarket Data API v2 uses cursor-only pagination. The unversioned v1
# wallet feeds were retired; do not fall back to an endpoint that no longer
# serves current data.
DATA_API = "https://data-api.polymarket.com"
TRADE_ENDPOINTS = (f"{DATA_API}/v2/trades",)
ACTIVITY_ENDPOINTS = (f"{DATA_API}/v2/activity",)
POSITIONS_ENDPOINT = f"{DATA_API}/v2/positions"


# Settings an operator may change from Telegram. Values are validated here
# and persisted in the ledger; env variables remain the defaults.
SETTINGS_SPEC: dict[str, tuple] = {
    "copy_size_mode": ("choice", ("adaptive", "scale", "fixed", "exact")),
    "copy_scale": ("float", 0.0001, 10.0),
    "copy_shares": ("float", 1.0, 100000.0),
    "copy_adaptive_utilization": ("float", 0.10, 1.0),
    "copy_max_trade_pct": ("float", 0.0, 100.0),
    "copy_max_market_pct": ("float", 0.0, 100.0),
    "copy_max_exposure_pct": ("float", 0.0, 100.0),
    "copy_max_slip": ("float", 0.0, 0.50),
    "copy_aggregate": ("bool",),
    "notify_fills": ("bool",),
    "enabled_assets": ("assets",),
    "order_clip_usd": ("float", 1.0, 1000.0),
    "max_window_risk_usd": ("float", 5.0, 100000.0),
    "max_total_exposure_usd": ("float", 10.0, 1000000.0),
    "max_daily_loss_usd": ("float", 0.0, 1000000.0),
    "max_consecutive_losses": ("int", 0, 1000),
    # Real account: limits as a share of the money on the exchange.
    "live_window_pct": ("float", 0.5, 25.0),
    "live_total_pct": ("float", 1.0, 80.0),
    "live_daily_loss_pct": ("float", 0.0, 50.0),
    "enabled_timeframes": ("timeframes",),
}


def validate_setting(key: str, value: Any) -> Any:
    """Return the normalized value or raise ValueError with a Russian message."""
    from .config import ASSETS

    spec = SETTINGS_SPEC.get(key)
    if spec is None:
        raise ValueError(f"Неизвестная настройка: {key}")
    kind = spec[0]
    if kind == "choice":
        text = str(value or "").strip().lower()
        if text not in spec[1]:
            raise ValueError("Допустимые значения: " + ", ".join(spec[1]))
        return text
    if kind == "float":
        try:
            number = float(str(value).replace(",", ".").replace("%", "").strip())
        except (TypeError, ValueError):
            raise ValueError("Нужно число") from None
        if not math.isfinite(number) or number < spec[1] or number > spec[2]:
            raise ValueError(f"Допустимо от {spec[1]:g} до {spec[2]:g}")
        return number
    if kind == "bool":
        if isinstance(value, bool):
            return value
        text = str(value).strip().lower()
        if text in ("1", "true", "yes", "on", "да", "вкл"):
            return True
        if text in ("0", "false", "no", "off", "нет", "выкл"):
            return False
        raise ValueError("Нужно да/нет")
    if kind == "int":
        try:
            number = int(float(str(value).strip()))
        except (TypeError, ValueError):
            raise ValueError("Нужно целое число") from None
        if number < spec[1] or number > spec[2]:
            raise ValueError(f"Допустимо от {spec[1]} до {spec[2]}")
        return number
    if kind == "timeframes":
        from .config import TIMEFRAMES

        items = value if isinstance(value, (list, tuple)) else str(value).replace(" ", ",").split(",")
        picked = [str(i).strip().lower() for i in items if str(i).strip().lower() in TIMEFRAMES]
        picked = list(dict.fromkeys(picked))
        if not picked:
            raise ValueError("Нужно хотя бы одно окно из: " + ", ".join(TIMEFRAMES))
        return picked
    if kind == "assets":
        items = value if isinstance(value, (list, tuple)) else str(value).replace(" ", ",").split(",")
        picked = []
        for item in items:
            name = str(item).strip().upper()
            if name and name in ASSETS and name not in picked:
                picked.append(name)
        if not picked:
            raise ValueError("Нужен хотя бы один актив из: " + ", ".join(ASSETS))
        return picked
    raise ValueError(f"Неизвестный тип настройки {kind}")


class _NoProfiles:
    """Stand-in wallet registry for engines that do not copy a wallet."""

    def active(self):
        return None

    def list_profiles(self) -> list:
        return []

    def set_mode(self, *_args) -> None:
        return None

    def set_active(self, *_args) -> None:
        raise RuntimeError("wallet profiles are only available in copy_wallet mode")

    def ensure(self, *_args, **_kwargs):
        raise RuntimeError("wallet profiles are only available in copy_wallet mode")

    def close(self) -> None:
        return None


class OrderBookNotFound(RuntimeError):
    """CLOB has no book for the supplied token id (HTTP 404)."""


def _window_bases(timeframe: str, sec: int, now: float) -> list[int]:
    """Start timestamps of the window that contains ``now``.

    4h and daily crypto markets are midnight-to-midnight US Eastern, not UTC.
    """
    if timeframe == "4h":
        phases = (0, 3600)
    elif timeframe == "1d":
        phases = (4 * 3600, 5 * 3600)
    else:
        phases = (0,)
    bases: list[int] = []
    for phase in phases:
        base = int((now - phase) // sec) * sec + phase
        if base not in bases:
            bases.append(base)
    return bases


def _strategy_title(strategy: str) -> str:
    if strategy == "copy_wallet":
        return "Копия сделок кошелька · PAPER"
    return "Мейкер-стратегия (как прибыльные кошельки) · PAPER"


def _size_mode_text(cfg) -> str:
    mode = getattr(cfg, "copy_size_mode", "exact")
    if mode == "fixed":
        return f"фиксированный размер {cfg.copy_shares:g} шар"
    if mode == "adaptive":
        utilization = float(getattr(cfg, "copy_adaptive_utilization", 0.70)) * 100
        return (
            "адаптивный размер = размер кошелька × "
            f"({utilization:g}% нашего капитала / позиции + свободный pUSD кошелька), максимум 1:1"
        )
    if mode == "scale":
        if getattr(cfg, "copy_scale_auto", False):
            return "размер = размер кошелька × (наш капитал / стоимость кошелька)"
        return f"размер = размер кошелька × {cfg.copy_scale:g}"
    return "размер 1:1 по каждой сделке отдельно (точность до 0.000001 акции, без переноса остатка)"


def _scope_text(cfg) -> str:
    prefixes = list(getattr(cfg, "copy_slug_prefixes", []) or [])
    assets = list(getattr(cfg, "enabled_assets", []) or [])
    scope = "активы: " + ", ".join(assets) if assets else "все активы"
    if not prefixes:
        return f"{scope}; рынки целевого кошелька"
    return f"{scope}; фильтры рынков: " + ", ".join(prefixes)


def _strategy_lines(cfg) -> list[str]:
    if cfg.strategy == "copy_wallet":
        return [
            "Только бумага. LIVE для этого режима не включается.",
            f"Кошелёк {cfg.copy_wallet}.",
            f"{_size_mode_text(cfg)}. {_scope_text(cfg)}.",
            f"Допуск цены {cfg.copy_max_slip:g}: покупка до цены кошелька плюс допуск, продажа до цены минус допуск; тейкерская комиссия списывается.",
            "Это PAPER-копия после публичного исполнения: наши сделки проходят как TAKER. Maker-очередь кошелька из публичной ленты не видна.",
            "Новые BUY и SPLIT копируются только в разрешённых активах; SELL, MERGE и REDEEM могут закрывать ранее импортированные позиции других активов.",
            "Недобранный остаток пишется как PARTIAL или SKIPPED. Теневой PnL считается с начала наблюдения и не включает позиции, открытые до старта бота.",
        ]
    frames = ", ".join(TF_RU.get(t, t) for t in cfg.enabled_timeframes)
    daily = (f"если за день потеряно ${cfg.max_daily_loss_usd:g}, бот остановится до завтра"
             if cfg.max_daily_loss_usd else "стоп на день выключен")
    return [
        f"Рынки: {', '.join(cfg.enabled_assets)} «вырастет или упадёт», на {frames}.",
        "Бот не покупает «по рынку». Он заранее ставит заявки «куплю по такой-то цене» и ждёт продавца. "
        "За такие заявки биржа комиссию не берёт.",
        *((
            "Бот следит за живой ценой BTC (биржа Binance) и сам считает шансы, например «вырастет 60%». "
            "Считает так же, как рынок подводит итог: средняя цена BTC в конце против средней в начале.",
            (f"Стиль mo-money: покупает только фаворита — сторону, которой модель даёт не меньше "
             f"{getattr(cfg, 'maker_fav_min', 0.65) * 100:g}%, и платит не дороже оценки + "
             f"{getattr(cfg, 'maker_fav_over', 0.03) * 100:g}¢. Дешёвую сторону не покупает. "
             "Если рынок развернулся и фаворитом стала другая сторона — докупает её: это и есть хедж. "
             "Если BTC резко пошёл против заявки — заявка сразу отменяется."
             if getattr(cfg, "maker_style", "classic") == "momo" else
             f"Покупает, только если цена хотя бы на {cfg.maker_min_edge * 100:g}¢ ниже его оценки. "
             "Если BTC резко пошёл против заявки — заявка сразу отменяется."),
            "Нет свежей цены BTC — новых ставок нет; бот только докупает вторую сторону, если пара выходит не дороже $1.",
            f"Заявки ставятся «лесенкой»: до {cfg.ladder_rungs} штук по {cfg.rung_shares:g} акций, каждая на 1¢ дешевле.",
        ) if getattr(cfg, "maker_fair", True) else (
            "Вход: сторона-фаворит с ценой 55–95¢, лесенка до 6 заявок по 10 акций с шагом 1¢.",
            (f"В 5-минутных рынках с {cfg.maker_quiet_from_s} по {cfg.maker_quiet_to_s} с новые заявки не ставятся."
             if cfg.maker_quiet_to_s > cfg.maker_quiet_from_s else "Пауза в середине рынка выключена."),
        )),
        *(("Купленные пары «Вверх+Вниз» дешевле $1 сразу меняются на $1 — эта прибыль уже без риска. "
           "Остальное ждёт итога рынка.",)
          if getattr(cfg, "maker_style", "classic") == "momo" and getattr(cfg, "maker_fair", True) else (
            "Когда одна сторона куплена, бот пытается купить и вторую так, чтобы пара вместе стоила "
            f"не дороже ${cfg.pair_sum_hedge:g}"
            + (" и не дороже его оценки." if not getattr(cfg, "maker_hedge_over", 0) else
               f" и не дороже оценки + {cfg.maker_hedge_over * 100:g}¢."),
            "Пара «Вверх+Вниз» дешевле $1 сразу меняется на $1 — эта прибыль уже без риска.")),
        *((f"Если BTC мечется сильнее {getattr(cfg, 'maker_max_vol_bps', 0):g} б.п. в секунду (в среднем за 10 минут), "
           "бот не ставит новых заявок и снимает стоящие: в такие часы заявки исполняются в основном себе в убыток.",)
          if getattr(cfg, "maker_fair", True) and getattr(cfg, "maker_max_vol_bps", 0) > 0 else ()),
        *((f"Если за последние {getattr(cfg, 'maker_trend_s', 0):g} с BTC заметно сдвинулся "
           f"(больше {getattr(cfg, 'maker_trend_z', 0):g} обычного движения за это время), бот не ставит заявки "
           "на сторону против движения: при падении — на «Вверх», при росте — на «Вниз». Другая сторона торгуется как обычно.",)
          if getattr(cfg, "maker_fair", True) and getattr(cfg, "maker_trend_s", 0) > 0
          and getattr(cfg, "maker_trend_z", 0) > 0 else ()),
        *((f"В последние {getattr(cfg, 'maker_late_cheap_s', 0):g} с рынка бот не ставит заявки на сторону, "
           f"которую модель оценивает ниже {getattr(cfg, 'maker_late_cheap_p', 0) * 100:g}% "
           "(даже чтобы закрыть пару): такие покупки чаще всего проигрывают.",)
          if getattr(cfg, "maker_fair", True) and getattr(cfg, "maker_late_cheap_s", 0) > 0
          and getattr(cfg, "maker_late_cheap_p", 0) > 0 else ()),
        "Остальное ждёт итога рынка: победившая сторона платит $1 за акцию, проигравшая — $0.",
        "Заявки стоят с начала рынка и до 3 секунд до конца. Бот ничего не продаёт.",
        f"Сколько ставит: заявка ${cfg.order_clip_usd:g}, в один рынок до ${cfg.max_window_risk_usd:g}, "
        f"во всех сразу до ${cfg.max_total_exposure_usd:g}; {daily}.",
    ]


TF_RU = {"5m": "5 мин", "15m": "15 мин", "1h": "1 час", "4h": "4 часа", "1d": "1 день"}


def _window_end(slug: str) -> float | None:
    bounds = _slug_bounds(slug)
    if bounds is None:
        return None
    return bounds[3]


def _slug_bounds(slug: str) -> tuple[str, str, float, float] | None:
    """asset, timeframe, start, end from ``btc-updown-5m-1795266600``."""
    parts = slug.split("-")
    if len(parts) != 4 or parts[1] != "updown":
        return None
    timeframe = parts[2]
    sec = WINDOW_SECONDS.get(timeframe)
    if not sec:
        return None
    try:
        start = int(parts[3])
    except ValueError:
        return None
    return parts[0].upper(), timeframe, float(start), float(start + sec)


def _asset_timeframe(slug: str) -> tuple[str, str]:
    """Asset and window label from a slug, without assuming an up/down market."""
    parts = str(slug or "").split("-")
    asset = parts[0].upper() if parts and parts[0] else "?"
    timeframe = "other"
    if len(parts) >= 3 and parts[1].lower() == "updown":
        timeframe = parts[2].lower()
    return asset, timeframe


def _iso_ts(value: Any) -> float:
    """ISO-8601 from Gamma/CLOB to a unix timestamp. 0 when unparsable."""
    text = str(value or "").strip()
    if not text:
        return 0.0
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return 0.0
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def _row_timestamp(row: dict) -> float | None:
    try:
        return float(row.get("timestamp"))
    except (TypeError, ValueError):
        return None


def _oldest_timestamp(rows: list[dict]) -> float | None:
    oldest: float | None = None
    for row in rows:
        ts = _row_timestamp(row)
        if ts is None:
            continue
        oldest = ts if oldest is None else min(oldest, ts)
    return oldest


def _oldest_unseen_ts(rows: list[dict], seen: set[str]) -> float | None:
    oldest: float | None = None
    for key, row in _enumerate_prints(rows):
        if key in seen:
            continue
        ts = _row_timestamp(row)
        if ts is None:
            continue
        oldest = ts if oldest is None else min(oldest, ts)
    return oldest


def _print_fingerprint(row: dict) -> str:
    """Stable identity of one tape row, without its place in the page.

    Two identical buys in one transaction share this fingerprint. The
    occurrence number added by ``_enumerate_prints`` keeps both of them,
    and the same number comes back on the next fetch so the row is not
    counted twice.
    """
    return "|".join(
        str(row.get(name) or "")
        for name in (
            "transaction_hash", "proxy_wallet", "side", "size", "price",
            "outcome", "timestamp", "token_id",
        )
    )


def _enumerate_prints(rows: list[dict]) -> list[tuple[str, dict]]:
    counts: dict[str, int] = {}
    numbered: list[tuple[str, dict]] = []
    for row in rows:
        fp = _print_fingerprint(row)
        n = counts.get(fp, 0)
        counts[fp] = n + 1
        numbered.append((f"{fp}#{n}", row))
    return numbered


def _wallet_page_limit(*, seeded: bool, seed_on_start: bool) -> int:
    """Drain unseen pages until a fully-known page or the hard safety cap.

    Limiting deep pagination to bootstrap could strand older unseen fills
    behind a known first page after a burst larger than 200 records.
    """
    return COPY_API_MAX_PAGES


def _trade_query(
    condition_id: str, cursor: str | None, now_ms: int, *, taker_only: bool,
) -> dict[str, str]:
    """CloudFront caches /v2/trades for 300s. A fresh `_` bypasses that."""
    params = {
        "condition": condition_id,
        "limit": "200",
        "taker_only": "true" if taker_only else "false",
        "_": str(now_ms),
    }
    if cursor:
        params["cursor"] = cursor
    return params


@dataclass
class Window:
    slug: str
    asset: str
    timeframe: str
    condition_id: str
    tokens: dict[str, str]
    start_ts: float
    end_ts: float  # 0 = unknown (non up/down event without a published close)
    tick: Decimal
    min_shares: Decimal
    fee_rate: Decimal
    fee_exponent: Decimal
    orders: dict[str, str] = field(default_factory=dict)  # "Up@0.42" -> order id
    seen_prints: set[str] = field(default_factory=set)
    # key -> time.time() when this full-tape row was first observed.
    pending: dict[str, float] = field(default_factory=dict)
    # Newest trade timestamp that has waited out the settle delay. 0 = none yet.
    settled_tape_ts: float = 0.0
    prints_seeded: bool = False
    resolved: bool = False
    reported: bool = False
    # Last quoting decision, for diagnostics (/api/state windows[].plan).
    plan: dict = field(default_factory=dict)
    # Real-money account: on-chain merge / redeem run in the background and
    # are booked only after the exchange confirmed them.
    live_merge_task: Any = None
    live_merge_done: Decimal | None = None
    live_redeem_task: Any = None
    live_redeemed: bool = False
    # Copy-mode bookkeeping: marks are only cosmetic, so they refresh slower
    # than the trade loop; resolution checks are rate limited too.
    marks_at: float = 0.0
    resolve_at: float = 0.0
    # Last public-tape poll for paper maker fills (throttled separately from
    # the fast quoting loop to respect Data API limits).
    tape_at: float = 0.0

    @property
    def seconds_from_start(self) -> float:
        if self.start_ts <= 0:
            return 0.0
        return time.time() - self.start_ts

    @property
    def seconds_to_end(self) -> float:
        if self.end_ts <= 0:
            return math.inf
        return self.end_ts - time.time()


class TradingEngine:
    def __init__(self, cfg: BotConfig) -> None:
        self.cfg = cfg
        # Each public target address has an isolated PAPER SQLite ledger.
        # The wallet registry belongs to the copier only. A second engine (the
        # maker account) must neither read it (it would redirect db_path to the
        # copier's database) nor write it (it rewrites stored bankrolls).
        if cfg.strategy == "copy_wallet":
            self.profile_store = WalletProfileStore(
                cfg.db_path, cfg.copy_wallet, cfg.copy_size_mode, cfg.bankroll_usd
            )
        else:
            self.profile_store = _NoProfiles()
        active_profile = self.profile_store.active()
        if active_profile:
            cfg.copy_wallet = str(active_profile["address"])
            cfg.db_path = str(active_profile["db_path"])
            cfg.copy_size_mode = str(active_profile["size_mode"])
            cfg.bankroll_usd = float(active_profile["bankroll_usd"])
            if cfg.copy_size_mode == "adaptive":
                cfg.copy_scale_auto = True
        # Only a requested destructive reset locks during construction;
        # ordinary test/replay engines acquire the lifetime lock in start().
        self.ledger = Ledger(cfg.db_path, acquire_process_lock=bool(cfg.paper_reset_id), scope_wallet=cfg.copy_wallet if cfg.strategy == "copy_wallet" else "")
        # A reset request is a one-time, idempotent operation. The full DB is
        # backed up before PAPER rows and snapshots are cleared.
        # Real money only for an explicitly configured live account
        # (LIVE_ENABLED + Deposit Wallet + Session Key); everything else is PAPER.
        self.mode = "live" if (cfg.trading_mode == "live" and cfg.live_ready) else "paper"
        self._reset_error = ""
        if self.mode == "paper" and cfg.strategy == "copy_wallet" and cfg.paper_reset_id:
            try:
                try:
                    reset = self.ledger.backup_and_reset_paper_history(cfg.paper_reset_id)
                except Exception as exc:  # noqa: BLE001
                    # Fail safe: no backup, no reset. Keep the existing history,
                    # stay paused and tell the operator instead of crash-looping.
                    self._reset_error = f"{type(exc).__name__}: {exc}"
                    log.error("PAPER_HISTORY_RESET not applied (history kept): %s", self._reset_error)
                    reset = {"reset": False, "failed": True}
                if reset.get("failed"):
                    pass
                elif reset["reset"]:
                    log.info(
                        "PAPER_HISTORY_RESET complete backup=%s cleared=%s reset_id=%s",
                        reset["backup_path"], reset["counts"], cfg.paper_reset_id,
                    )
                else:
                    log.info("PAPER_HISTORY_RESET already applied reset_id=%s", cfg.paper_reset_id)
            finally:
                self.ledger.release_process_lock()
        if self.mode == "paper" and cfg.strategy == "maker_ladder" and getattr(cfg, "maker_reset_id", ""):
            self._maker_fresh_start(cfg.maker_reset_id)
        self._apply_runtime_settings()
        self._copy_seed_after_ts = self.ledger.paper_history_reset_at()
        self._copy_reset_after_ts = self._copy_seed_after_ts
        saved = self.ledger.load_portfolio(self.mode)
        self._copy_position_seed_at_by_slug: dict[str, float] = {}
        self._copy_snapshot_at = 0.0
        if isinstance(saved, dict):
            try:
                snapshot_at = float(saved.get("copy_snapshot_at") or 0.0)
                if math.isfinite(snapshot_at) and snapshot_at > 0:
                    self._copy_snapshot_at = snapshot_at
            except (TypeError, ValueError):
                pass
            for slug, stamp in (saved.get("copy_position_seed_at_by_slug") or {}).items():
                try:
                    value = float(stamp)
                except (TypeError, ValueError):
                    continue
                if slug and math.isfinite(value) and value > 0:
                    self._copy_position_seed_at_by_slug[str(slug)] = value
        self._fresh_account = saved is None
        self._copy_positions_ready = not (
            self.mode == "paper" and self.cfg.strategy == "copy_wallet"
            and self._fresh_account and self.cfg.copy_import_positions
        )
        self.consecutive_losses = 0
        self.manual_pause = False
        self.copy = CopyBook()
        if saved and "portfolio" in saved:
            self.portfolio = Portfolio.from_dict(saved["portfolio"])
            self.consecutive_losses = int(saved.get("consecutive_losses") or 0)
            self.manual_pause = bool(saved.get("manual_pause"))
            self.copy = CopyBook.from_dict(saved.get("copy"))
        elif saved and "cash" in saved:
            self.portfolio = Portfolio.from_dict(saved)
            self.manual_pause = bool(saved.get("manual_pause"))
        else:
            bank = D(str(cfg.bankroll_usd))
            self.portfolio = Portfolio(initial_cash=bank, cash=bank)
        # Copy state lives in its own key now: seen ids are large and should
        # not be rewritten on every fill. Fall back to the legacy combined blob.
        stored_copy = self.ledger.load_copy(self.mode)
        if stored_copy is not None:
            self.copy = CopyBook.from_dict(stored_copy)
        self._copy_seed_after_ts = max(self._copy_seed_after_ts, self.copy.seed_cutoff)
        self._merge_inbox_seen()
        self._copy_meta_saved = self._copy_meta_sig()
        for event_id in self.ledger.applied_events(self.mode):
            self.copy.mark_applied(event_id)
        self._restored_pending = self.copy.restore_pending(
            self.ledger.load_copy_pending(self.mode)
        )
        # Below-minimum source fills waiting to be combined (persisted).
        self.aggregator = Aggregator.from_list(self.ledger.load_aggregates(self.mode))
        held_in_buckets = {m.event_id for b in self.aggregator.buckets for m in b.members}
        if held_in_buckets:
            # A crash between bucket save and queue save must not run an event twice.
            for job in self.copy.jobs:
                if job.event_id in held_in_buckets:
                    job.done = True
        self._copy_dirty = False
        self._accounting_check: dict[str, Any] = {}
        self._replay = None
        self._replay_seq = 0
        self._last_accounting_check = 0.0
        self._ensure_journal_opening()
        if self.mode == "live":
            self.paper = LiveBroker(self.portfolio)
            # A real account always starts stopped; the owner switches it on.
            self.paused = True
        else:
            self.paper = PaperBroker(self.portfolio, trade_through=self._trade_through(), latency_s=self._order_latency())
        self._live_client_factory = create_owner_client
        self._live_error = ""
        self._live_offset: Decimal | None = None
        self._live_balance: Decimal | None = None
        self._live_mismatch = 0
        self._live_checked_at = 0.0
        self._live_rpc = ""
        self._live_restrictions: dict[str, Any] = {}
        self._live_unfunded = False
        self._live_drift_stop = False
        self._live_deposit_seen = 0
        self._live_deposit_amount: Decimal | None = None
        self.live_was_on = False
        self.windows: dict[str, Window] = {}
        self.marks: dict[tuple[str, str], Decimal] = {}
        self.mark_updated_at: dict[tuple[str, str], float] = {}
        # Best bids are volatile process memory unless explicitly checkpointed.
        # Restore the last known bid so a deploy does not silently revalue every
        # open lot at its average entry price.
        if isinstance(saved, dict):
            for item in saved.get("marks") or []:
                if not isinstance(item, dict):
                    continue
                slug = str(item.get("slug") or "")
                outcome = str(item.get("outcome") or "")
                try:
                    price = D(item.get("best_bid"))
                    updated_at = float(item.get("updated_at") or 0.0)
                except (TypeError, ValueError):
                    continue
                if slug and outcome and price.is_finite() and 0 <= price <= 1 and math.isfinite(updated_at) and updated_at > 0:
                    key = (slug, outcome)
                    self.marks[key] = price
                    self.mark_updated_at[key] = updated_at
        self.running = False
        # A pause from the dashboard is saved. auto_start only applies when
        # nobody has paused by hand. The daily-loss halt is separate and does
        # not clear this flag when the UTC day rolls.
        self.paused = self.manual_pause or not cfg.auto_start
        self.halt_reason = ""
        self._halt_day = ""
        self.errors: list[str] = []
        self._error_times: list[float] = []
        self.events: list[str] = []
        self._tasks: list[asyncio.Task] = []
        self._session: aiohttp.ClientSession | None = None
        self._notify: Notify | None = None
        self._last_equity_ts = 0.0
        self._last_activity_poll = 0.0
        self._last_copy_persist = 0.0
        self._last_pending_persist = 0.0
        self._copy_scale_retry_at = 0.0
        self._copy_scale_updated_at = 0.0
        self._feed_endpoint: dict[str, str] = {}
        self._stuck_noted: set[str] = set()
        self._resolution_conflict: set[str] = set()
        self._stale_tape: set[str] = set()
        # Short-lived caches keep a burst of wallet fills from re-fetching the
        # same book several times and from hammering Gamma when a market is
        # not published yet.
        self._book_cache: dict[str, tuple[list, list, float]] = {}
        # token -> server timestamp / min_order_size / tick_size of the last book.
        self._book_meta: dict[str, dict[str, Any]] = {}
        # Real-time books for the maker strategy (read-only public WebSocket).
        self.stream: MarketStream | None = (
            MarketStream() if cfg.strategy == "maker_ladder" and getattr(cfg, "maker_ws", True) else None
        )
        # Live BTC spot for the fair-value model (read-only public stream).
        self.spot: SpotFeed | None = (
            SpotFeed() if cfg.strategy == "maker_ladder" and getattr(cfg, "maker_fair", True) else None
        )
        self._last_fair: dict[str, float] = {}
        self._last_book_ok = 0.0
        self._last_tape_ok = 0.0
        self._last_db_ok = 0.0
        self._last_db_error = 0.0
        self._started_at = time.time()
        self._book_tasks: dict[str, asyncio.Task] = {}
        self._meta_retry_at: dict[str, float] = {}
        self._note_last: dict[str, float] = {}
        self._copy_last_lag = 0.0
        self._copy_detection_lag = 0.0
        self._copy_execution_lag = 0.0
        self._copy_latency_samples: list[dict[str, float]] = []
        if isinstance(stored_copy, dict):
            for sample in (stored_copy.get("latency_samples") or [])[-1000:]:
                if not isinstance(sample, dict):
                    continue
                try:
                    values = {key: float(sample[key]) for key in ("detection", "execution", "total")}
                except (KeyError, TypeError, ValueError):
                    continue
                if all(math.isfinite(value) and value >= 0 for value in values.values()):
                    self._copy_latency_samples.append(values)
        self._copy_last_seen_at = 0.0
        self._copy_backoff_until = 0.0
        self._copy_feed_started_at = 0.0
        self._copy_feed_last_ok: dict[str, float] = {}
        self._copy_feed_alerted: set[str] = set()
        # One clock for the latency-critical copy path. Tests freeze it; in
        # production it is wall time.
        self._clock: Callable[[], float] = time.time
        self._preset_note = ""
        if cfg.strategy_preset not in ("mo_money",):
            self._preset_note = (
                f"Пресет «{cfg.strategy_preset}» больше не используется. "
                "Работают измеренные правила mo-money."
            )

    def set_notifier(self, fn: Notify) -> None:
        self._notify = fn

    def list_copy_wallets(self) -> list[dict[str, Any]]:
        return self.profile_store.list_profiles()

    def add_copy_wallet(self, address: str) -> dict[str, Any]:
        if not is_valid_wallet_address(address):
            raise ValueError("Неверный адрес. Вставь публичный адрес 0x и 40 шестнадцатеричных символов.")
        return self.profile_store.ensure(
            address, "adaptive", self.cfg.bankroll_usd
        )

    def _apply_runtime_settings(self) -> None:
        try:
            saved = self.ledger.load_settings()
        except Exception as exc:  # noqa: BLE001
            log.warning("runtime settings: %s", exc)
            return
        for key, value in saved.items():
            try:
                setattr(self.cfg, key, validate_setting(key, value))
            except ValueError as exc:
                log.warning("ignored saved setting %s=%r: %s", key, value, exc)
        if self.cfg.copy_size_mode == "adaptive":
            self.cfg.copy_scale_auto = True
        elif self.cfg.copy_size_mode == "scale" and "copy_scale" in saved:
            self.cfg.copy_scale_auto = False

    def settings(self) -> dict[str, Any]:
        return {key: getattr(self.cfg, key) for key in SETTINGS_SPEC}

    def update_setting(self, key: str, value: Any) -> Any:
        """Validate, apply and persist one operator setting. Returns the stored value."""
        normalized = validate_setting(key, value)
        if key == "copy_size_mode":
            self.set_copy_size_mode(normalized)
            return normalized
        saved = self.ledger.load_settings()
        saved[key] = normalized
        self.ledger.save_settings(saved)
        setattr(self.cfg, key, normalized)
        if key.startswith("live_"):
            self._live_resize()
        if key == "copy_scale" and self.cfg.copy_size_mode == "scale":
            self.cfg.copy_scale_auto = False
        if key in ("copy_scale", "copy_adaptive_utilization"):
            self._copy_scale_value = None
            self._copy_scale_updated_at = 0.0
        self._note("INFO", f"Настройка изменена: {key} = {normalized}")
        return normalized

    def adjust_capital(self, amount: Decimal | str | float) -> Decimal:
        """Add or withdraw virtual capital through the journal (not income)."""
        with self.portfolio.source("operator:capital"):
            applied = self.portfolio.adjust_capital(D(str(amount)))
        self._live_resize()
        self._persist(copy=False)
        self._copy_scale_value = None
        self._copy_scale_updated_at = 0.0
        self._note("INFO", f"Учебные деньги: {'+' if applied > 0 else '−'}${abs(applied)}. Теперь стартовая сумма "
                   f"${self.portfolio.initial_cash} (это не прибыль и не убыток)", notify=True)
        return applied

    def align_twin_capital(self, twin: "TradingEngine", flag: str = "twin_capital_aligned_v1") -> Decimal:
        """Once: give the cautious twin the paper money the owner added to this account.

        Both start from the same bankroll; from now on the Telegram button
        adds to both. Saved in the twin's database, so it never repeats.
        """
        if twin is None or twin.ledger.get_flag(flag):
            return _ZERO
        gap = usdc(self.portfolio.initial_cash - twin.portfolio.initial_cash)
        applied = twin.adjust_capital(gap) if gap > 0 else _ZERO
        twin.ledger.set_flag(flag, True)
        return applied

    def set_copy_size_mode(self, mode: str) -> int:
        mode = str(mode or "").strip().lower()
        if mode not in ("adaptive", "scale", "fixed", "exact"):
            raise ValueError("Доступны режимы ADAPTIVE, SCALE, FIXED и EXACT.")
        self.cfg.copy_size_mode = mode
        self.cfg.copy_scale_auto = mode == "adaptive"
        try:
            saved = self.ledger.load_settings()
            saved["copy_size_mode"] = mode
            self.ledger.save_settings(saved)
        except Exception as exc:  # noqa: BLE001
            log.warning("save size mode: %s", exc)
        self._copy_scale_value = None
        self._copy_scale_updated_at = 0.0
        self._copy_scale_retry_at = 0.0
        self.profile_store.set_mode(self.cfg.copy_wallet, mode)
        open_positions = sum(
            1 for book in self.portfolio.markets.values()
            for lot in book.outcomes.values() if lot.shares > 0
        )
        self._note(
            "INFO",
            "Режим размера сделок: " + {
                "adaptive": "ADAPTIVE (от баланса, с резервом)",
                "scale": f"SCALE (коэффициент {self.cfg.copy_scale:g})",
                "fixed": f"FIXED ({self.cfg.copy_shares:g} шт.)",
                "exact": "EXACT (строго 1:1)",
            }[mode],
            notify=False,
        )
        return open_positions

    async def switch_copy_wallet(self, address: str) -> dict[str, Any]:
        """Switch source attribution while retaining the shared PAPER account."""
        address = str(address or "").strip().lower()
        if not is_valid_wallet_address(address):
            raise ValueError("Неверный адрес кошелька.")
        if self.cfg.strategy != "copy_wallet" or self.mode != "paper":
            raise RuntimeError("Переключение доступно только в PAPER copy-wallet.")
        current = self.cfg.copy_wallet.lower()
        profile = self.profile_store.ensure(
            address, "adaptive", self.cfg.bankroll_usd
        )
        if address == current:
            return {"changed": False, "profile": profile}

        was_running = self.running
        notifier = self._notify
        old_db_path = self.cfg.db_path
        old_mode = self.cfg.copy_size_mode
        old_bankroll = self.cfg.bankroll_usd
        old_scale_auto = self.cfg.copy_scale_auto
        await self.stop()
        # The profile registry is separate from the per-wallet trading ledger.
        # Close its SQLite handle before the replacement engine opens the same
        # registry; this avoids accumulating one connection per wallet switch.
        try:
            self.profile_store.close()
        except Exception:  # noqa: BLE001
            log.debug("profile registry was already closed", exc_info=True)

        registry = WalletProfileStore(
            old_db_path, current, old_mode, old_bankroll
        )
        registry.set_active(address)
        registry.close()
        self.cfg.copy_wallet = address
        self.cfg.db_path = str(profile["db_path"])
        self.cfg.copy_size_mode = str(profile["size_mode"])
        self.cfg.bankroll_usd = float(profile["bankroll_usd"])
        self.cfg.copy_scale_auto = (
            True if self.cfg.copy_size_mode == "adaptive"
            else False if self.cfg.copy_size_mode == "exact"
            else old_scale_auto
        )

        try:
            replacement = TradingEngine(self.cfg)
        except Exception:
            self.cfg.copy_wallet = current
            self.cfg.db_path = old_db_path
            self.cfg.copy_size_mode = old_mode
            self.cfg.bankroll_usd = old_bankroll
            self.cfg.copy_scale_auto = old_scale_auto
            registry = WalletProfileStore(old_db_path, current, old_mode, old_bankroll)
            registry.set_active(current)
            registry.close()
            fallback = TradingEngine(self.cfg)
            self.__dict__.clear()
            self.__dict__.update(fallback.__dict__)
            if notifier is not None:
                self.set_notifier(notifier)
            if was_running:
                await self.start()
                if not self.manual_pause:
                    self.resume()
            raise
        self.__dict__.clear()
        self.__dict__.update(replacement.__dict__)
        if notifier is not None:
            self.set_notifier(notifier)
        try:
            if was_running:
                await self.start()
                # Resume only when this profile itself is not manually paused.
                if not self.manual_pause:
                    self.resume()
        except Exception:
            # Do not leave Telegram pointing at a half-started profile. Restore
            # the previous profile and reopen its ledger before returning error.
            try:
                await self.stop()
            except Exception:
                pass
            self.cfg.copy_wallet = current
            self.cfg.db_path = old_db_path
            self.cfg.copy_size_mode = old_mode
            self.cfg.bankroll_usd = old_bankroll
            self.cfg.copy_scale_auto = old_scale_auto
            registry = WalletProfileStore(old_db_path, current, old_mode, old_bankroll)
            registry.set_active(current)
            registry.close()
            fallback = TradingEngine(self.cfg)
            self.__dict__.clear()
            self.__dict__.update(fallback.__dict__)
            if notifier is not None:
                self.set_notifier(notifier)
            if was_running:
                await self.start()
                if not self.manual_pause:
                    self.resume()
            raise
        return {"changed": True, "profile": profile}

    def _note(self, level: str, msg: str, notify: bool = False) -> None:
        line = f"{time.strftime('%H:%M:%S')} | {msg}"
        self.events.append(line)
        self.events = self.events[-80:]
        if level == "ERROR":
            self.errors.append(line)
            self.errors = self.errors[-40:]
            self._error_times.append(time.time())
            self._error_times = self._error_times[-200:]
            log.error("%s", msg)
        else:
            log.info("%s", msg)
        if notify and self._notify is not None:
            try:
                result = self._notify(msg)
                if asyncio.iscoroutine(result):
                    asyncio.get_running_loop().create_task(result)
            except Exception:  # noqa: BLE001
                log.exception("notify failed")

    def _note_once(self, key: str, level: str, msg: str, every: float = 30.0) -> None:
        """Log a recurring condition without flooding the event feed."""
        now = time.monotonic()
        # A key seen for the first time is always reported: monotonic() can be
        # smaller than ``every`` right after a host boots (fresh container).
        last = self._note_last.get(key)
        if every > 0 and last is not None and now - last < every:
            return
        self._note_last[key] = now
        self._note(level, msg)

    def _set_mark(self, slug: str, outcome: str, best_bid: Decimal) -> None:
        """Remember a best bid and when it was observed."""
        price = D(best_bid)
        if not price.is_finite() or price < 0 or price > 1:
            return
        key = (str(slug), str(outcome))
        self.marks[key] = price
        self.mark_updated_at[key] = self._clock()

    def _mark_coverage(self) -> dict[str, int]:
        """Count open lots with fresh, cached, or missing best-bid marks."""
        now = self._clock()
        positions = fresh = cached = fallback = 0
        for slug, book in self.portfolio.markets.items():
            if book.closed:
                continue
            for outcome, lot in book.outcomes.items():
                if lot.shares <= 0:
                    continue
                positions += 1
                key = (slug, outcome)
                updated_at = self.mark_updated_at.get(key)
                if key not in self.marks or updated_at is None:
                    fallback += 1
                elif max(0.0, now - updated_at) <= 30:
                    fresh += 1
                else:
                    cached += 1
        return {
            "positions": positions,
            "fresh": fresh,
            "cached": cached,
            "entry_fallback": fallback,
        }

    def _valuation_complete(self) -> bool:
        """Only fresh best-bid marks are valid for aggregate equity/PnL."""
        coverage = self._mark_coverage()
        return coverage["fresh"] == coverage["positions"]

    def _conservative_sizing_equity(self, now: float | None = None) -> Decimal:
        """Lower-bound PAPER equity for adaptive sizing without stale mark fallbacks.

        Cash and reserved collateral are always known. Open lots contribute only
        when their best-bid mark is fresh; missing/stale marks are valued at zero
        for sizing. This is deliberately conservative, but it lets a new PAPER
        account begin copying while its imported positions are still acquiring
        live marks instead of deadlocking on complete mark coverage.
        """
        stamp = self._clock() if now is None else float(now)
        equity = self.portfolio.cash + self.portfolio.reserved
        for slug, book in self.portfolio.markets.items():
            if book.closed:
                continue
            for outcome, lot in book.outcomes.items():
                if lot.shares <= 0:
                    continue
                key = (slug, outcome)
                price = self.marks.get(key)
                updated_at = self.mark_updated_at.get(key)
                if price is None or updated_at is None:
                    continue
                if max(0.0, stamp - updated_at) <= 30.0:
                    equity += lot.shares * price
        return usdc(max(_ZERO, equity))

    def _persist(self, *, copy: bool = True) -> None:
        """Save the portfolio. Copy history is saved on its own slower cadence.

        ``copy.seen_tx`` holds thousands of ids. Rewriting it on every fill
        would make each tick a multi-megabyte SQLite write and slow the
        latency-critical path down. The portfolio snapshot is small and is
        written immediately; ``copy`` state is flushed a few times a minute.
        """
        if self.cfg.strategy == "copy_wallet" and self.cfg.copy_import_positions and not self._copy_positions_ready:
            return
        blob = self._portfolio_blob()
        entries = self.portfolio.take_journal()
        try:
            self.ledger.save_portfolio(self.mode, blob, journal=entries)
        except Exception as exc:  # noqa: BLE001
            # Keep the journal entries: the next successful snapshot write
            # commits them together with the state they describe.
            self.portfolio.restore_journal(entries)
            log.warning("persist: %s", exc)
        if copy:
            self._persist_copy()

    def _portfolio_blob(self) -> dict:
        """The one portfolio snapshot shape every checkpoint writes."""
        return {
            "portfolio": self.portfolio.to_dict(),
            "consecutive_losses": self.consecutive_losses,
            "manual_pause": self.manual_pause,
            "copy_position_seed_at_by_slug": self._copy_position_seed_at_by_slug,
            "copy_snapshot_at": self._copy_snapshot_at,
            "marks": [
                {
                    "slug": slug,
                    "outcome": outcome,
                    "best_bid": str(price),
                    "updated_at": self.mark_updated_at.get((slug, outcome), 0.0),
                }
                for (slug, outcome), price in self.marks.items()
            ],
        }

    def _ensure_journal_opening(self) -> None:
        """Start the journal from the current state on databases that predate it.

        Non-destructive migration: existing rows and snapshots are untouched;
        the OPENING entry records the state the replay starts from.
        """
        try:
            if self.ledger.journal_count(self.mode) == 0:
                self.ledger.append_journal(self.mode, [self.portfolio.opening_entry()])
        except Exception as exc:  # noqa: BLE001
            log.warning("journal opening: %s", exc)

    def verify_accounting(self, *, full: bool = False) -> dict[str, Any]:
        """Check invariants and replay the journal against the live state.

        The replay is incremental: committed entries are applied once and the
        running totals are kept. ``full`` rebuilds it from the first entry.
        Uncommitted entries are compared on a throwaway copy.
        """
        import copy as _copy

        from .journal import JournalReplay

        problems = self.portfolio.check_invariants()
        if full or self._replay is None:
            self._replay = JournalReplay()
            self._replay_seq = 0
        try:
            for seq, entry in self.ledger.journal_entries(self.mode, after_seq=self._replay_seq):
                self._replay.apply(entry)
                self._replay_seq = seq
        except Exception as exc:  # noqa: BLE001
            problems.append(f"журнал не прочитан: {exc}")
        replay = self._replay
        if self.portfolio.journal:
            replay = _copy.deepcopy(self._replay)
            replay.extend(self.portfolio.journal)
        problems.extend(replay.compare(self.portfolio))
        result = {
            "ok": not problems,
            "problems": problems,
            "journal_entries": replay.entries,
            "journal_last_seq": self._replay_seq,
            "by_op": dict(replay.by_op),
            "checked_at": time.time(),
        }
        previous_ok = bool(self._accounting_check.get("ok", True))
        self._accounting_check = result
        if problems and previous_ok:
            self._note(
                "ERROR",
                "🔴 Деньги в учёте не сходятся: " + "; ".join(problems[:3]),
                notify=True,
            )
        return result

    def _merge_inbox_seen(self) -> None:
        """Every event in the inbox was observed: never treat it as new again."""
        try:
            ids = self.ledger.recent_event_ids(self.mode, int(self.cfg.copy_seen_limit))
        except Exception as exc:  # noqa: BLE001
            log.warning("inbox seen ids: %s", exc)
            return
        for event_id in ids:
            if event_id not in self.copy._seen:
                self.copy._seen.add(event_id)
                self.copy.seen_tx.append(event_id)
        limit = int(self.cfg.copy_seen_limit)
        if len(self.copy.seen_tx) > limit:
            drop = self.copy.seen_tx[:-limit]
            self.copy.seen_tx = self.copy.seen_tx[-limit:]
            keep = set(self.copy.seen_tx)
            for old in drop:
                if old not in keep:
                    self.copy._seen.discard(old)

    def _copy_meta_sig(self) -> str:
        """Fields of the copy blob that must be durable immediately when they change."""
        return json.dumps([
            bool(self.copy.seeded), bool(self.copy.seeded_activity), float(self.copy.seed_cutoff),
            sorted(self.copy.feed_catchup.items()), sorted(self.copy.feed_cursor.items()),
        ])

    def _copy_checkpoint(self, *, with_copy_blob: bool, events: list[dict] | None = None) -> None:
        """Durably save portfolio + pending queue + new inbox rows in one transaction.

        The multi-megabyte copy blob (seen ids, shadow book) is only included
        when its seed/cursor state changed; otherwise it is flushed on the
        slower ``_persist_copy`` cadence, because observed events are already
        durable in the ``copy_events`` inbox.

        Raises on failure: callers must not execute events SQLite could not save.
        """
        blob = self._portfolio_blob()
        entries = self.portfolio.take_journal()
        sig = self._copy_meta_sig()
        include_blob = with_copy_blob or sig != self._copy_meta_saved
        try:
            self.ledger.save_copy_checkpoint(
                self.mode, blob,
                self._copy_state_blob() if include_blob else None,
                self.copy.pending_rows(), journal=entries, events=events,
            )
        except Exception:
            self.portfolio.restore_journal(entries)
            raise
        if include_blob:
            self._copy_meta_saved = sig
            self._last_copy_persist = time.monotonic()
            self._copy_dirty = False
        else:
            self._copy_dirty = True

    def _copy_state_blob(self) -> dict:
        blob = self.copy.to_dict()
        blob["latency_samples"] = list(self._copy_latency_samples[-1000:])
        return blob

    def _persist_copy(self, *, force: bool = False) -> None:
        if self.cfg.strategy != "copy_wallet":
            return
        if self.cfg.copy_import_positions and not self._copy_positions_ready:
            return
        now = time.monotonic()
        if not force and now - self._last_copy_persist < 20.0:
            self._copy_dirty = True
            return
        try:
            if force or now - self._last_pending_persist >= 1.0:
                self.ledger.save_copy_pending(self.mode, self.copy.pending_rows())
                self._last_pending_persist = now
        except Exception as exc:  # noqa: BLE001
            log.warning("persist copy pending: %s", exc)
        try:
            self.ledger.save_copy(self.mode, self._copy_state_blob())
            self._last_copy_persist = now
            self._copy_dirty = False
        except Exception as exc:  # noqa: BLE001
            log.warning("persist copy: %s", exc)

    def _delete_legacy_files(self) -> None:
        paths = list(self.cfg.legacy_db_delete or [])
        if not paths:
            return
        from .cleanup import delete_legacy_files, volume_root_from_env

        for item in delete_legacy_files(
            paths,
            volume_root=volume_root_from_env(),
            db_path=self.cfg.db_path,
        ):
            detail = f" — {item.reason}" if item.reason else ""
            self._note("INFO", f"LEGACY_DB_DELETE {item.status}: {item.path}{detail}")

    async def start(self) -> None:
        self.ledger.acquire_process_lock()
        if self.mode != "live":
            self._live_resize()
        self._delete_legacy_files()
        # Many short, parallel API calls: keep connections warm instead of a
        # new TLS handshake per poll. Latency here is the copy lag.
        connector = aiohttp.TCPConnector(
            limit=32,
            limit_per_host=16,
            ttl_dns_cache=300,
            enable_cleanup_closed=True,
        )
        self._session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=12, connect=5),
            trust_env=True,  # honour standard HTTPS_PROXY / SSL_CERT_FILE if set
            connector=connector,
            headers={"User-Agent": "PolyBot/2 copy-wallet"},
        )
        self._copy_feed_started_at = time.monotonic()
        if (
            self.mode == "paper" and self.cfg.strategy == "copy_wallet"
            and self._fresh_account and self.cfg.copy_import_positions
        ):
            if self.ledger.wallet_positions_imported(self.mode, self.cfg.copy_wallet):
                self._copy_positions_ready = True
            else:
                self._copy_positions_ready = await self._import_wallet_positions()
                if not self._copy_positions_ready:
                    self.paused = True
                    self._note(
                        "ERROR",
                        "Не удалось безопасно импортировать открытые позиции кошелька. "
                        "Копирование не начнётся; снимок будет повторно запрошен при следующем старте.",
                        notify=True,
                    )
        if self.cfg.strategy == "copy_wallet":
            if not is_valid_wallet_address(self.cfg.copy_wallet):
                self.paused = True
                self._note("ERROR", "COPY_WALLET имеет неверный формат адреса. Копирование остановлено.", notify=True)
            else:
                self._note("INFO", f"COPY_WALLET target: {self.cfg.copy_wallet.lower()}")
                self._note(
                    "INFO",
                    f"Копирование: {_size_mode_text(self.cfg)} · {_scope_text(self.cfg)} · "
                    f"опрос {self.cfg.copy_poll_s:g} с · допуск {self.cfg.copy_max_slip:g}",
                )
                if self._restored_pending:
                    self._note(
                        "INFO",
                        f"В очереди восстановлено событий кошелька: {self._restored_pending}.",
                    )
                if not self.copy.seeded and self.cfg.copy_seed_on_start:
                    self._note(
                        "INFO",
                        "Первый опрос ленты станет точкой отсчёта: старые сделки не копируются.",
                    )
        if self._preset_note:
            self._note("INFO", self._preset_note, notify=True)
        if getattr(self, "_fresh_note", ""):
            self._note("INFO", self._fresh_note, notify=True)
            self._fresh_note = ""
        if self._reset_error:
            self.paused = True
            self.manual_pause = True
            self._note(
                "ERROR",
                "Сброс истории НЕ выполнен, старая история сохранена без изменений: "
                + self._reset_error,
                notify=True,
            )
        if self.mode != "live":
            self.mode = "paper"
        self._release_stale_paper_locks()
        check = self.verify_accounting(full=True)
        if check["ok"]:
            self._note(
                "INFO",
                f"Проверка учёта после старта: всё сходится ({check['journal_entries']} записей журнала).",
            )
        if self.cfg.live_requested and self.mode != "live":
            self._note(
                "ERROR",
                "LIVE запрошен в настройках, но бот работает только в PAPER. Реальные ордера невозможны.",
                notify=True,
            )
        why = "LIVE (реальные деньги)" if self.mode == "live" else ("DRY_RUN" if self.cfg.dry_run else "paper")
        name = "copy-wallet" if self.cfg.strategy == "copy_wallet" else "мейкер"
        self._note(
            "INFO",
            f"{why}: банк ${self.portfolio.cash} · {name} · "
            + (
                _scope_text(self.cfg)
                if self.cfg.strategy == "copy_wallet"
                else f"{','.join(self.cfg.enabled_assets)} {','.join(self.cfg.enabled_timeframes)}"
            )
            + (" · без SELL" if self.cfg.strategy != "copy_wallet" else ""),
            notify=True,
        )
        self.running = True
        self._tasks = [
            asyncio.create_task(self._discover_loop(), name="discover"),
            asyncio.create_task(self._trade_loop(), name="trade"),
            asyncio.create_task(self._housekeep_loop(), name="housekeep"),
        ]
        if self.cfg.strategy == "copy_wallet":
            self._tasks.append(asyncio.create_task(self._copy_wallet_loop(), name="copy-wallet"))
        if self.stream is not None and self._session is not None:
            self._tasks.append(asyncio.create_task(self.stream.run(self._session), name="market-ws"))
        if self.spot is not None and self._session is not None:
            self._tasks.append(asyncio.create_task(self.spot.run(self._session), name="spot-feed"))
        if self.mode == "live":
            await self._live_start()

    async def stop(self) -> None:
        self.running = False
        if self.mode == "live" and getattr(self.paper, "client", None) is not None:
            try:
                await self.paper.cancel_everything()
            except Exception as exc:  # noqa: BLE001
                log.warning("live stop cancel: %s", exc)
            self.paper.stop()
            # Book the last fills the exchange reported while cancelling, so
            # the next start does not find shares the ledger never saw.
            for window in list(self.windows.values()):
                for fill in self.paper.drain_fills(set(window.tokens.values())):
                    self._apply_fill(window, fill, persist=False)
            self.paper.release_after_fills()
        if self.stream is not None:
            self.stream.stop()
        if self.spot is not None:
            self.spot.stop()
        for task in self._tasks:
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
        self._cancel_all()
        self._persist()
        self._persist_copy(force=True)
        if self._session is not None:
            await self._session.close()
            self._session = None
        self.ledger.close()
        try:
            self.profile_store.close()
        except Exception:
            pass

    def pause(self) -> None:
        self.manual_pause = True
        self.paused = True
        if self.mode == "live":
            self._set_live_armed(False)
        self._cancel_all()
        if self.mode == "live" and getattr(self.paper, "client", None) is not None:
            try:
                asyncio.get_running_loop().create_task(self.paper.cancel_everything())
            except RuntimeError:
                pass
        self._persist()
        self._note("INFO", "⏸ Пауза. Бот не делает новых ставок. Уже купленное ждёт итога рынка.", notify=True)

    # ---- paper accounts on hold while real money trades --------------------

    held: bool = False

    def hold(self) -> None:
        """Paper: no new bets while the real account trades.

        Not a manual pause: it is not saved as the owner's choice, so the
        account comes back by itself when real trading is switched off.
        Bets already bought still wait for their market result.
        """
        self.held = True
        self.paused = True
        self._cancel_all()
        self._persist()

    def release_hold(self) -> None:
        if not self.held:
            return
        self.held = False
        if not self.manual_pause:
            self.resume()

    def live_wind_down(self) -> dict[str, Any]:
        """What the real account still has to finish before it can stop."""
        open_markets = sorted(
            slug for slug, book in self.portfolio.markets.items()
            if not (book.resolved or book.closed)
        )
        orders = len(getattr(self.paper, "orders", {}) or {}) + len(getattr(self.paper, "ghosts", {}) or {})
        chain = self._live_chain_pending()
        done = not open_markets and orders == 0 and self.portfolio.reserved == 0 and not chain
        return {"done": done, "open_markets": open_markets, "orders": orders, "chain_pending": chain}

    async def live_final_check(self) -> dict[str, Any]:
        """Compare the books with the exchange balance, then take the balance as final.

        Called once every real bet is settled. ``gap`` is what the books did
        not explain (0 when everything matched); it is booked as a deposit or
        withdrawal, never as profit.
        """
        balance = await self.paper.collateral_balance()
        book = self.portfolio.cash + self.portfolio.reserved
        offset = self._live_offset if self._live_offset is not None else (balance - book)
        gap = usdc(balance - book - offset)
        if abs(gap) < D("0.01"):
            gap = _ZERO
        await self._live_reconcile()
        stats = self.statistics()
        return {"balance": str(usdc(balance)), "gap": str(gap), "drift_stop": self._live_drift_stop,
                "pnl": str(stats.get("total_pnl")), "day_pnl": str(stats.get("day_pnl")),
                "markets": stats.get("markets", 0), "wins": stats.get("wins", 0),
                "losses": stats.get("losses", 0)}

    def resume(self) -> None:
        if self.held:
            self._note("INFO", "Учебный счёт на паузе, пока торгуют реальные деньги.", notify=True)
            return
        if self.cfg.strategy == "copy_wallet" and not self._copy_positions_ready:
            self._note("ERROR", "Возобновление отклонено: не завершён импорт открытых позиций кошелька.", notify=True)
            return
        if self.mode == "live" and (self._live_error or getattr(self.paper, "client", None) is None):
            self._note("ERROR", "Реальные деньги не включились: " + (self._live_error or "нет подключения к бирже"), notify=True)
            return
        # Resume clears the loss streak (that is what the button says), but it
        # is not an override for the daily-loss stop.
        self.consecutive_losses = 0
        self._refresh_halt()
        if self.halt_reason:
            self.paused = True
            self._persist()
            self._note("ERROR", f"Не включился: сработал стоп по убыткам ({self.halt_reason}). Бот продолжит завтра (UTC).", notify=True)
            return
        self.manual_pause = False
        self.paused = False
        self._persist()
        if self.mode == "live":
            self._set_live_armed(True)
        self._note("INFO", "▶️ Бот снова торгует.", notify=True)

    def set_preset(self, key: str) -> bool:
        # One measured strategy. The button stays so old menus do not 400.
        self._note("INFO", "Стратегия одна: mo-money (лестница мейкер-бидов, пара ≤ 99¢, MERGE, REDEEM).", notify=True)
        return key == "mo_money"

    def update_risk_limits(
        self,
        order_clip_usd: float | None = None,
        max_window_risk_usd: float | None = None,
        max_daily_loss_usd: float | None = None,
        enabled_assets: list[str] | None = None,
    ) -> None:
        if order_clip_usd is not None:
            self.cfg.order_clip_usd = max(1.0, float(order_clip_usd))
        if max_window_risk_usd is not None:
            self.cfg.max_window_risk_usd = max(5.0, float(max_window_risk_usd))
        if max_daily_loss_usd is not None:
            self.cfg.max_daily_loss_usd = max(0.0, float(max_daily_loss_usd))
        if enabled_assets is not None:
            from .config import ASSETS
            selected = [
                str(asset).strip().upper()
                for asset in enabled_assets
                if str(asset).strip().upper() in ASSETS
            ]
            if selected:
                self.cfg.enabled_assets = selected
        self._note("INFO", "Лимиты обновлены", notify=False)

    async def emergency_kill(self) -> dict[str, Any]:
        self.paused = True
        self._cancel_all()
        if self.cfg.strategy == "copy_wallet":
            # The copier mirrors the wallet's own merges. Merging pairs here
            # would invent a cash flow the wallet never made, so the stop only
            # ends copying; open positions settle with the market.
            self._note(
                "ERROR",
                "Аварийный стоп: копирование остановлено. Открытые позиции "
                "остаются до итога рынка.",
                notify=True,
            )
            self._persist()
            return {"merged_pnl": 0.0}
        merged = _ZERO
        for window in list(self.windows.values()):
            pnl = await self._merge(window)
            merged += pnl
        self._note("ERROR", f"Аварийный стоп. Зафиксировано merge на ${merged}", notify=True)
        self._persist()
        return {"merged_pnl": float(merged)}

    def _cancel_all(self) -> None:
        self.paper.cancel_all()
        for window in self.windows.values():
            window.orders.clear()

    async def _discover_loop(self) -> None:
        while self.running:
            try:
                await self._discover()
                # The next 5m/15m window is discovered ahead of its open, so
                # its book is already streaming when quoting starts at +1 s.
                self._sync_stream_tokens()
            except Exception as exc:  # noqa: BLE001
                self._note("ERROR", f"Поиск окон: {exc}")
            await asyncio.sleep(8)

    def _release_stale_paper_locks(self) -> None:
        """Return cash reserved for orders that did not survive a restart.

        Live: every exchange order is cancelled at start, so no lock survives.
        """
        alive = set(self.paper.orders) | set(self.paper.ghosts)
        stale = [order_id for order_id in self.portfolio.locks if order_id not in alive]
        if not stale:
            return
        for order_id in stale:
            self.portfolio.unlock(order_id)
        self._persist()
        self._note("INFO", f"Сняты залоги заявок, которых больше нет: {len(stale)}")

    async def _discover(self) -> None:
        await self._recover_open_books()
        if self.cfg.strategy == "copy_wallet":
            # Markets are created on demand from the target wallet feed,
            # while CopyBook enforces the configured asset allowlist.
            return
        now = time.time()
        for asset in self.cfg.enabled_assets:
            for tf in self.cfg.enabled_timeframes:
                sec = WINDOW_SECONDS.get(tf)
                if not sec:
                    continue
                # 5m/15m/1h start on the UTC grid. 4h and 1d follow US Eastern,
                # so the phase is 0 or 4h in summer and 1h or 5h in winter.
                # 5m and 15m also look at the next window. Longer ones do not.
                offsets = (0, 1) if tf in ("5m", "15m") else (0,)
                for base in _window_bases(tf, sec, now):
                    for offset in offsets:
                        start = base + offset * sec
                        end = start + sec
                        if end < now - 30:
                            continue
                        slug = f"{asset.lower()}-updown-{tf}-{int(start)}"
                        if slug in self.windows:
                            continue
                        meta = await self._gamma(slug)
                        if not meta:
                            continue
                        self.windows[slug] = self._window_from_meta(slug, meta, start, end)

    def _window_from_meta(
        self, slug: str, meta: dict, start: float | None = None, end: float | None = None,
    ) -> Window:
        asset, timeframe = _asset_timeframe(slug)
        return Window(
            slug=slug,
            asset=str(meta.get("asset") or asset),
            timeframe=str(meta.get("timeframe") or timeframe),
            condition_id=str(meta.get("condition_id") or ""),
            tokens=dict(meta.get("tokens") or {}),
            start_ts=float(start if start is not None else meta.get("start_ts") or 0),
            end_ts=float(end if end is not None else meta.get("end_ts") or 0),
            tick=D(meta.get("tick") or "0.01"),
            min_shares=D(meta.get("min_shares") or "5"),
            fee_rate=D(meta.get("fee_rate") or "0"),
            fee_exponent=D(meta.get("fee_exponent") or "1"),
        )

    async def _recover_open_books(self) -> None:
        """Put every unresolved book back on the loop, even if its window ended."""
        for slug, book in self.portfolio.markets.items():
            if book.resolved or book.closed or slug in self.windows:
                continue
            bounds = _slug_bounds(slug)
            asset, timeframe, start, end = bounds if bounds else (*_asset_timeframe(slug), 0.0, 0.0)
            meta = await self._market_meta(slug, book.condition_id)
            if not meta:
                # Even without metadata the outcome names are in the ledger.
                # A window built from them lets the official winner be matched
                # later instead of leaving the position open forever.
                meta = {
                    "tokens": {name: "" for name in book.outcomes},
                    "condition_id": book.condition_id,
                    "asset": book.asset or asset,
                    "timeframe": book.timeframe or timeframe,
                    "fee_rate": 0,
                }
            self.windows[slug] = self._window_from_meta(slug, meta, start, end)

    async def _market_meta(self, slug: str, condition_id: str = "") -> dict | None:
        """Gamma first, then CLOB. Both publish outcome names and token ids."""
        meta = await self._gamma(slug, condition_id)
        if meta:
            return meta
        if condition_id:
            return await self._clob_meta(condition_id, slug)
        return None

    async def _gamma(self, slug: str, condition_id: str = "") -> dict | None:
        if self._session is None:
            return None
        try:
            async with self._session.get(
                "https://gamma-api.polymarket.com/events",
                params={"slug": slug, "_": str(int(time.time() * 1000))},
            ) as response:
                if response.status != 200:
                    self._note_once("gamma-status", "ERROR", f"Gamma HTTP {response.status} {slug}", 60)
                    return None
                payload = await response.json(content_type=None)
        except Exception as exc:  # noqa: BLE001
            self._note_once("gamma-net", "ERROR", f"Gamma {slug}: {exc}", 60)
            return None
        if not payload:
            return None
        event = payload[0] if isinstance(payload, list) else payload
        if not isinstance(event, dict):
            return None
        markets = [item for item in (event.get("markets") or []) if isinstance(item, dict)]
        if not markets:
            return None
        market = markets[0]
        if condition_id:
            for item in markets:
                if str(item.get("conditionId") or "").lower() == condition_id.lower():
                    market = item
                    break
        else:
            for item in markets:
                names = _json_list(item.get("outcomes"))
                if len(names) == 2:
                    market = item
                    break
        outcomes = _json_list(market.get("outcomes"))
        token_ids = _json_list(market.get("clobTokenIds"))
        if not outcomes or not token_ids or len(outcomes) != len(token_ids):
            return None
        tokens = {str(name): str(token) for name, token in zip(outcomes, token_ids) if str(name)}
        if len(tokens) < 2:
            return None
        asset, timeframe = _asset_timeframe(slug)
        schedule = market.get("feeSchedule") or {}
        if isinstance(schedule, str):
            try:
                schedule = json.loads(schedule)
            except (TypeError, ValueError):
                schedule = {}
        if not isinstance(schedule, dict):
            schedule = {}
        if schedule.get("rate") is not None:
            fee_rate = D(schedule.get("rate"))
        else:
            fee_rate = fallback_taker_fee_rate(asset, timeframe)
        fee_exp = D(schedule.get("exponent") or 1)
        start_ts = _iso_ts(market.get("startDate") or event.get("startDate") or market.get("eventStartTime"))
        end_ts = _iso_ts(market.get("endDate") or event.get("endDate") or market.get("endDateIso"))
        bounds = _slug_bounds(slug)
        if bounds is not None:
            start_ts, end_ts = bounds[2], bounds[3]
        tick = market.get("orderPriceMinTickSize") or market.get("minimum_tick_size") or "0.01"
        min_shares = market.get("orderMinSize") or market.get("min_order_size") or "5"
        return {
            "condition_id": str(market.get("conditionId") or condition_id or ""),
            "tokens": tokens,
            "tick": D(tick),
            "min_shares": D(min_shares),
            "fee_rate": fee_rate,
            "fee_exponent": fee_exp,
            "start_ts": float(start_ts or 0),
            "end_ts": float(end_ts or 0),
            "asset": asset,
            "timeframe": timeframe,
        }

    async def _clob_meta(self, condition_id: str, slug: str = "") -> dict | None:
        payload = await self._get_json(f"https://clob.polymarket.com/markets/{condition_id}")
        if not isinstance(payload, dict):
            return None
        tokens: dict[str, str] = {}
        for entry in payload.get("tokens") or []:
            if not isinstance(entry, dict):
                continue
            name = str(entry.get("outcome") or entry.get("name") or "").strip()
            token = str(entry.get("token_id") or entry.get("tokenId") or "").strip()
            if name and token:
                tokens[name] = token
        if len(tokens) < 2:
            return None
        asset, timeframe = _asset_timeframe(slug)
        bounds = _slug_bounds(slug)
        start_ts = _iso_ts(payload.get("start_date") or payload.get("startDate"))
        end_ts = _iso_ts(payload.get("end_date_iso") or payload.get("endDate"))
        if bounds is not None:
            start_ts, end_ts = bounds[2], bounds[3]
        return {
            "condition_id": str(payload.get("condition_id") or condition_id),
            "tokens": tokens,
            "tick": D(payload.get("minimum_tick_size") or payload.get("tick_size") or "0.01"),
            "min_shares": D(payload.get("min_order_size") or "5"),
            "fee_rate": fallback_taker_fee_rate(asset, timeframe),
            "fee_exponent": Decimal(1),
            "start_ts": float(start_ts or 0),
            "end_ts": float(end_ts or 0),
            "asset": asset,
            "timeframe": timeframe,
        }

    async def _ensure_window(
        self,
        slug: str,
        *,
        condition_id: str = "",
        token_id: str = "",
        outcome: str = "",
    ) -> Window | None:
        """Create a window for any market the wallet touches, not a fixed list."""
        existing = self.windows.get(slug)
        if existing is not None and len(existing.tokens) >= 2:
            return existing
        now = self._clock()
        retry_at = self._meta_retry_at.get(slug, 0.0)
        if retry_at > now:
            return existing
        meta = await self._market_meta(slug, condition_id)
        if meta and existing is not None:
            # A fallback window had one token. Fill in the real outcome map
            # so the official winner can still be determined later.
            existing.tokens = dict(meta.get("tokens") or existing.tokens)
            existing.condition_id = str(meta.get("condition_id") or existing.condition_id)
            existing.fee_rate = D(meta.get("fee_rate") or existing.fee_rate)
            existing.fee_exponent = D(meta.get("fee_exponent") or existing.fee_exponent)
            existing.min_shares = D(meta.get("min_shares") or existing.min_shares)
            existing.tick = D(meta.get("tick") or existing.tick)
            if not existing.start_ts:
                existing.start_ts = float(meta.get("start_ts") or 0)
            if not existing.end_ts:
                existing.end_ts = float(meta.get("end_ts") or 0)
            return existing
        if not meta:
            self._meta_retry_at[slug] = now + 3.0
            return None
        tokens = dict(meta.get("tokens") or {})
        if token_id and token_id not in tokens.values():
            # The row knows the token even if Gamma returned a stale market.
            if outcome and outcome not in tokens:
                tokens[outcome] = token_id
        if outcome and outcome not in tokens:
            self._meta_retry_at[slug] = now + 3.0
            return None
        window = self._window_from_meta(slug, meta)
        self.windows[slug] = window
        self._note(
            "INFO",
            f"Новый рынок в копировании: {slug} · {', '.join(window.tokens)}",
        )
        return window

    def _fallback_window(self, job) -> Window:
        """Last-resort metadata from the wallet row and the slug.

        Used only when Gamma and CLOB both stayed silent for several ticks.
        Token ids come from the row itself, so the copy can still be priced.
        """
        slug = job.slug
        asset, timeframe = _asset_timeframe(slug)
        bounds = _slug_bounds(slug)
        tokens = {}
        if job.outcome and job.token_id:
            tokens[job.outcome] = job.token_id
        return Window(
            slug=slug,
            asset=asset,
            timeframe=timeframe,
            condition_id=job.condition_id,
            tokens=tokens,
            start_ts=bounds[2] if bounds else 0.0,
            end_ts=bounds[3] if bounds else 0.0,
            tick=Decimal("0.01"),
            min_shares=Decimal("5"),
            fee_rate=fallback_taker_fee_rate(asset, timeframe),
            fee_exponent=Decimal(1),
        )

    async def _book(self, token_id: str) -> tuple[list, list]:
        if self.stream is not None and token_id:
            local = self.stream.book(token_id)
            if local is not None:
                self._last_book_ok = time.time()
                return local
        if self._session is None:
            raise RuntimeError("book session is not initialized")
        if not token_id:
            raise ValueError("book token_id is empty")
        last_error: Exception | None = None
        for attempt in range(2):
            try:
                async with self._session.get(
                    "https://clob.polymarket.com/book",
                    params={"token_id": token_id, "_": str(int(time.time() * 1000))},
                ) as response:
                    if response.status == 404:
                        body = (await response.text())[:120].strip()
                        detail = f"order book HTTP 404 (token …{token_id[-12:]})"
                        if body:
                            detail += f": {body}"
                        raise OrderBookNotFound(detail)
                    if response.status != 200:
                        raise RuntimeError(f"order book HTTP {response.status}")
                    payload = await response.json(content_type=None)
                if (
                    not isinstance(payload, dict)
                    or not isinstance(payload.get("bids"), list)
                    or not isinstance(payload.get("asks"), list)
                ):
                    # A schema error will not heal in 120 ms; fail fast.
                    raise ValueError("order book response has an invalid shape")
                # A valid empty book is [], []; transport/API failures are raised.
                self._last_book_ok = time.time()
                self._book_meta[token_id] = {
                    "timestamp": payload.get("timestamp"),
                    "min_order_size": payload.get("min_order_size"),
                    "tick_size": payload.get("tick_size"),
                    "received_at": time.time(),
                }
                return payload["bids"], payload["asks"]
            except (ValueError, OrderBookNotFound):
                raise
            except Exception as exc:  # noqa: BLE001
                last_error = exc
                if attempt == 0:
                    await asyncio.sleep(0.12)
        assert last_error is not None
        self._note_once("book-error", "ERROR", f"Стакан недоступен: {last_error}", 20)
        raise last_error

    def _book_task(self, token_id: str) -> asyncio.Task:
        """One in-flight book request per token, shared by every caller."""
        task = self._book_tasks.get(token_id)
        if task is not None and not task.done():
            return task
        task = asyncio.create_task(self._book(token_id))
        self._book_tasks[token_id] = task

        def _finished(done: asyncio.Task) -> None:
            self._book_tasks.pop(token_id, None)
            if done.cancelled():
                return
            error = done.exception()
            if error is None:
                bids, asks = done.result()
                self._book_cache[token_id] = (bids, asks, time.monotonic())
            else:
                # Read the exception so a background failure is not reported
                # as "never retrieved"; the caller that awaits gets it too.
                log.debug("book %s: %s", token_id, error)

        task.add_done_callback(_finished)
        return task

    async def _book_for(self, token_id: str) -> tuple[list, list]:
        """Cached book if fresh, otherwise the shared in-flight request."""
        cached = self._cached_book(token_id)
        if cached is not None:
            return cached
        bids, asks = await self._book_task(token_id)
        return bids, asks

    def _cached_book(self, token_id: str) -> tuple[list, list] | None:
        item = self._book_cache.get(token_id)
        if item is None:
            return None
        bids, asks, stored = item
        if time.monotonic() - stored > 1.5:
            return None
        return bids, asks

    def _consume_cached_book(self, token_id: str, side: str, taken: list[tuple[Decimal, Decimal]]) -> None:
        """Don't simulate using the same snapshot liquidity twice within its TTL."""
        cached = self._book_cache.get(token_id)
        if cached is None:
            return
        bids, asks, stored = cached
        remaining: dict[Decimal, Decimal] = {}
        for price, size in taken:
            remaining[price] = remaining.get(price, _ZERO) + size
        source = asks if side == "BUY" else bids
        updated = []
        for price, size in parse_levels(source):
            used = min(size, remaining.get(price, _ZERO))
            remaining[price] = remaining.get(price, _ZERO) - used
            if size > used:
                updated.append({"price": str(price), "size": str(size - used)})
        self._book_cache[token_id] = (bids, updated, stored) if side == "BUY" else (updated, asks, stored)

    async def _prefetch_books(self, token_ids: set[str]) -> None:
        """One book request per token for a burst of wallet fills.

        The copy loop applies events one at a time, so fetching all books in
        parallel first removes the serial network wait from the queue.
        """
        wanted = [token for token in token_ids if token and self._cached_book(token) is None]
        if not wanted or self._session is None:
            return
        # Shared tasks: an event that starts while these are in flight joins
        # the same request instead of opening a second one.
        await asyncio.gather(
            *(self._book_task(token) for token in wanted), return_exceptions=True,
        )

    async def _trade_loop(self) -> None:
        while self.running:
            try:
                self._refresh_halt()
                for window in list(self.windows.values()):
                    if window.resolved:
                        continue
                    try:
                        await self._on_window(window)
                    except Exception as exc:  # noqa: BLE001
                        # One bad market must not stop the other windows.
                        self._note_once(
                            f"window:{window.slug}", "ERROR",
                            f"Окно {window.slug}: {exc}", 30,
                        )
                if self.mode == "paper" and self.cfg.strategy != "copy_wallet":
                    # No per-window tape here. Only the 60s cap can fire,
                    # which is what unblocks a window whose tape has gone quiet.
                    self.paper.release_expired_ghosts(time.time(), self.cfg.tape_settle_s)
            except Exception as exc:  # noqa: BLE001
                self._note_once("trade-loop", "ERROR", f"Торговля: {exc}", 10)
            await self._wait_next_tick()

    async def _wait_next_tick(self) -> None:
        """Sleep until the next quoting pass, or earlier if BTC moved.

        A resting bid priced off the old BTC price is what fast sellers hit,
        so a move of MOVE_USD wakes the loop at once (at most every 0.1 s).
        """
        interval = self._loop_interval()
        if self.spot is None or not self.spot.healthy():
            await asyncio.sleep(interval)
            return
        await asyncio.sleep(0.1)
        moved = self.spot.moved_event()
        if moved.is_set():
            moved.clear()
            return
        try:
            await asyncio.wait_for(moved.wait(), timeout=max(0.0, interval - 0.1))
        except asyncio.TimeoutError:
            return
        moved.clear()

    def _loop_interval(self) -> float:
        """0.5 s with a live WebSocket book (no HTTP per tick), 2 s otherwise."""
        if self.stream is not None and self.stream.healthy():
            return float(getattr(self.cfg, "maker_loop_s", 0.5))
        return 2.0

    def _sync_stream_tokens(self) -> None:
        if self.stream is None:
            return
        tokens = {
            token for window in self.windows.values() if not window.resolved
            for token in window.tokens.values() if token
        }
        self.stream.set_tokens(tokens)

    def _refresh_halt(self) -> None:
        if self.cfg.strategy == "copy_wallet" and not self.cfg.copy_use_risk_limits:
            # A 1:1 copier must not stop because the demo account had a bad
            # day; cash on hand is still enforced per event. The day baseline
            # is still rolled so the panel resets at midnight UTC.
            if self._valuation_complete():
                self.portfolio.roll_day(self.portfolio.equity(self.marks))
            self.halt_reason = ""
            return
        equity = self.portfolio.equity(self.marks)
        if self._valuation_complete():
            self.portfolio.roll_day(equity)
        reason = ""
        daily = D(str(self.cfg.max_daily_loss_usd))
        if daily > 0 and self.portfolio.day_pnl(equity) <= -daily:
            reason = f"дневной лимит −${self.cfg.max_daily_loss_usd:.0f}"
        elif (daily > 0 and self.halt_reason.startswith("дневной лимит")
              and self._halt_day == self.portfolio.day_key):
            # Latched until the UTC day rolls: marks moving back above the
            # line must not switch trading on and off (and spam the chat).
            reason = self.halt_reason
        elif self.cfg.max_consecutive_losses and self.consecutive_losses >= self.cfg.max_consecutive_losses:
            reason = f"{self.consecutive_losses} убыточных окон подряд"
        if reason and reason != self.halt_reason:
            self.halt_reason = reason
            self._halt_day = self.portfolio.day_key
            if self.cfg.strategy != "copy_wallet":
                self._cancel_all()
            self._note("ERROR", f"🛑 Стоп по убыткам: {reason}. Новые ставки — завтра (UTC). Уже купленное ждёт итога.", notify=True)
        elif not reason:
            # The daily reset clears the halt only. A manual pause stays.
            self.halt_reason = ""

    async def _copy_wallet_loop(self) -> None:
        """Poll the target wallet independently of slower market-management work."""
        while self.running:
            started = time.monotonic()
            try:
                await self._copy_wallet_tick()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                self._note_once("copy-loop", "ERROR", f"Копирование кошелька: {exc}", 15)
            delay = max(0.05, float(self.cfg.copy_poll_s) - (time.monotonic() - started))
            if time.monotonic() < self._copy_backoff_until:
                delay = max(delay, self._copy_backoff_until - time.monotonic())
            await asyncio.sleep(delay)

    @classmethod
    def _copy_event_order(cls, row: dict) -> tuple:
        """Order same-block events by chain indexes when available.

        If the public feeds omit indexes, use the expected wallet lifecycle:
        SPLIT before fills, TRADE before MERGE, and REDEEM last. This is a
        deterministic fallback, not a claim that the API exposes chain order.
        """
        def integer(*names: str) -> int:
            for name in names:
                value = row.get(name)
                if value is None or value == "":
                    continue
                try:
                    return int(value)
                except (TypeError, ValueError):
                    continue
            return 0

        kind = str(row.get("type") or "TRADE").upper()
        priority = {"SPLIT": 0, "TRADE": 1, "MERGE": 2, "REDEEM": 3}.get(kind, 4)
        log_index_present = any(row.get(name) is not None for name in ("log_index", "logIndex"))
        log_index = integer("log_index", "logIndex") if log_index_present else priority
        sequence_id = integer("sequence_id", "sequenceId")
        return (
            cls._copy_row_timestamp(row),
            sequence_id,
            integer("block_number", "blockNumber"),
            integer("transaction_index", "transactionIndex"),
            str(row.get("transaction_hash") or row.get("transactionHash") or ""),
            0 if log_index_present else 1,
            log_index,
        )

    @staticmethod
    def _copy_row_timestamp(row: dict) -> float:
        try:
            stamp = float(row.get("timestamp") or 0)
        except (TypeError, ValueError):
            return 0.0
        if not math.isfinite(stamp):
            return 0.0
        if stamp > 1e11:
            stamp /= 1000.0
        return stamp

    def _seed_copy_stream(self, rows: list[dict], stream: str) -> tuple[int, list[dict]]:
        """Seed pre-reset events, but keep post-reset events for real copying."""
        cutoff = float(getattr(self, "_copy_seed_after_ts", 0.0) or 0.0)
        if cutoff <= 0 and not getattr(self, "_copy_position_seed_at_by_slug", {}) and not getattr(self, "_copy_snapshot_at", 0.0):
            old_rows, new_rows = rows, []
        else:
            old_rows, new_rows = [], []
            for row in rows:
                if self._copy_row_timestamp(row) > self._copy_event_cutoff(row):
                    new_rows.append(row)
                else:
                    old_rows.append(row)
        added = self.copy.seed(old_rows, cfg=self.cfg, stream=stream)
        return added, new_rows

    def _copy_event_cutoff(self, row: dict) -> float:
        """Combine reset time with the per-market snapshot watermark."""
        reset_cutoff = float(getattr(self, "_copy_reset_after_ts", 0.0) or 0.0)
        seed_cutoff = float(getattr(self, "_copy_seed_after_ts", 0.0) or 0.0)
        snapshot_at = float(getattr(self, "_copy_snapshot_at", 0.0) or 0.0)
        position_map = getattr(self, "_copy_position_seed_at_by_slug", {}) or {}
        slug = str(row.get("slug") or "")
        outcome = str(row.get("outcome") or "")
        if outcome:
            key = f"{slug}|{outcome}"
            position_cutoff = position_map.get(key)
            if position_cutoff is None:
                position_cutoff = snapshot_at or seed_cutoff
        else:
            market_cutoff = [
                float(stamp or 0.0)
                for key, stamp in position_map.items()
                if key.startswith(f"{slug}|")
            ]
            position_cutoff = max(market_cutoff) if market_cutoff else (snapshot_at or seed_cutoff)
        return max(reset_cutoff, float(position_cutoff or 0.0))

    def _copy_rows_after_reset(self, rows: list[dict]) -> list[dict]:
        """Reject pre-reset rows on every poll, including later API pages."""
        cutoff = float(getattr(self, "_copy_seed_after_ts", 0.0) or 0.0)
        if cutoff <= 0 and not self._copy_position_seed_at_by_slug and not self._copy_snapshot_at:
            return rows
        # A missing/invalid timestamp cannot be proven to belong to the new
        # PAPER run, so fail closed instead of replaying an unknown old fill.
        return [
            row for row in rows
            if self._copy_row_timestamp(row) > self._copy_event_cutoff(row)
        ]

    def _check_copy_feed_health(
        self,
        trades_ok: bool | None,
        activity_ok: bool | None,
        *,
        now: float | None = None,
    ) -> None:
        """Notify once on prolonged feed silence and once again on recovery."""
        now = time.monotonic() if now is None else float(now)
        checks = (
            ("trades", trades_ok, float(self.cfg.copy_feed_stale_s)),
            (
                "activity",
                activity_ok,
                max(float(self.cfg.copy_feed_stale_s), 3.0 * float(self.cfg.copy_activity_poll_s)),
            ),
        )
        for name, ok, threshold in checks:
            if ok is None:
                continue
            if ok:
                self._copy_feed_last_ok[name] = now
                if name in self._copy_feed_alerted:
                    self._copy_feed_alerted.discard(name)
                    self._note("INFO", f"Лента кошелька {name} восстановилась.", notify=True)
                continue
            last_ok = self._copy_feed_last_ok.get(name, self._copy_feed_started_at or now)
            if now - last_ok >= threshold and name not in self._copy_feed_alerted:
                self._copy_feed_alerted.add(name)
                self._note(
                    "ERROR",
                    f"Лента кошелька {name} не отвечает более {threshold:g} с. "
                    "Новые события этой ленты могут задерживаться.",
                    notify=True,
                )

    async def _copy_wallet_tick(self) -> None:
        """Copy every new wallet event: trades, merges, splits and redeems."""
        if not self._copy_positions_ready:
            return
        if not is_valid_wallet_address(self.cfg.copy_wallet) or self._session is None:
            return
        now = self._clock()
        if self.cfg.copy_seed_on_start and not self.copy.seeded and not self._copy_seed_after_ts:
            # Establish a durable baseline even when bootstrap spans many pages
            # or the first request fails. Late pages cannot replay old history.
            self._copy_seed_after_ts = float(int(now))
            self.copy.seed_cutoff = self._copy_seed_after_ts
            self._copy_checkpoint(with_copy_blob=True)
        monotonic_now = time.monotonic()
        # One complete trade feed is enough: takerOnly=false includes
        # maker and taker fills. Polling both views duplicates requests and
        # risks replaying a fill when the row fingerprints differ.
        want_activity = monotonic_now - self._last_activity_poll >= float(self.cfg.copy_activity_poll_s)
        tasks = [asyncio.create_task(self._fetch_wallet_trades())]
        if want_activity:
            tasks.append(asyncio.create_task(self._fetch_wallet_activity()))
        results = await asyncio.gather(*tasks, return_exceptions=True)
        trades = None if isinstance(results[0], BaseException) else results[0]
        activity = None
        if want_activity:
            self._last_activity_poll = time.monotonic()
            if len(results) > 1 and not isinstance(results[1], BaseException):
                activity = results[1]
        for outcome in results:
            if isinstance(outcome, BaseException):
                self._note_once(
                    "copy-feed-task", "ERROR", f"Лента кошелька: {outcome}", 20,
                )
        self._check_copy_feed_health(
            trades is not None,
            (activity is not None) if want_activity else None,
        )
        if trades is None and activity is None:
            self.copy.bump("feed_errors")
            self._copy_backoff_until = time.monotonic() + 2.0
            # Continue with the durable queue even when both feeds fail.

        incoming: list[dict] = []
        if trades is not None:
            if not self.copy.seeded:
                if self.cfg.copy_seed_on_start:
                    added, fresh = self._seed_copy_stream(trades, "trades")
                    incoming.extend(fresh)
                    self._note(
                        "INFO",
                        f"Точка отсчёта ленты: {added} старых исполнений не копируются; "
                        f"после сброса обнаружено {len(fresh)} новых.",
                    )
                else:
                    # Explicit backfill: the newest page is copied once.
                    self.copy.seeded = True
                    incoming.extend(trades)
            else:
                incoming.extend(trades)
        if activity is not None:
            if not self.copy.seeded_activity:
                if self.cfg.copy_seed_on_start:
                    added, fresh = self._seed_copy_stream(activity, "activity")
                    incoming.extend(
                        row for row in fresh
                        if str(row.get("type") or "").upper() not in ("TRADE", "REWARD", "MAKER_REBATE", "TAKER_REBATE")
                    )
                    self._note(
                        "INFO",
                        f"Точка отсчёта активности: {added} старых записей не копируются; "
                        f"после сброса обнаружено {len(fresh)} новых.",
                    )
                else:
                    self.copy.seeded_activity = True
                    incoming.extend(
                        row for row in activity
                        if str(row.get("type") or "").upper() not in ("TRADE", "REWARD", "MAKER_REBATE", "TAKER_REBATE")
                    )
            else:
                incoming.extend(
                    row for row in activity
                    if str(row.get("type") or "").upper() not in ("TRADE", "REWARD", "MAKER_REBATE", "TAKER_REBATE")
                )

        # Enforce the reset cutoff on EVERY poll, not only the initial seed.
        # Data API pagination can expose older pages several minutes later.
        incoming = self._copy_rows_after_reset(incoming)

        # Chronological order matters: the wallet's later fill may sell what
        # its earlier fill bought. Sizing carry is event-scoped and is never
        # transferred between these independent source fills.
        incoming.sort(key=self._copy_event_order)
        queued = 0
        observed: list[dict] = []
        for row in incoming:
            job = self.copy.observe(row, now=now, cfg=self.cfg)
            if job is not None:
                self._copy_last_seen_at = now
                self.copy.bump("observed")
                queued += 1
                observed.append(job.to_dict())
        # Persist new inbox rows, cursors and the queue together before
        # execution. Do not execute if SQLite cannot durably save them.
        self._copy_checkpoint(with_copy_blob=False, events=observed)

        # A market that never publishes metadata must not sit in the queue forever.
        for job in list(self.copy.jobs):
            if job.done:
                continue
            if now - job.detected_at > float(self.cfg.copy_pending_timeout_s):
                await self._skip_copy(job, "metadata timeout", now)

        if self.paused or self.halt_reason:
            reason = "paused" if self.paused else (self.halt_reason or "halt")
            for job in self.copy.due(now):
                await self._skip_copy(job, reason, now)
            for bucket in list(self.aggregator.buckets):
                await self._finish_bucket(bucket, now, skip_reason=reason)
            self._persist(copy=True)
            return

        due = self.copy.due(now)
        if due:
            await self._prefetch_books({
                job.token_id for job in due if job.kind == "TRADE" and job.token_id
            })
        for job in due:
            if job.done:
                continue
            started = time.monotonic()
            try:
                await self._execute_copy(job, self._clock())
            except asyncio.CancelledError:
                raise
            except sqlite3.Error:
                saved = self.ledger.load_portfolio(self.mode)
                copy_saved = self.ledger.load_copy(self.mode)
                if saved and copy_saved is not None:
                    self.portfolio = Portfolio.from_dict(saved["portfolio"])
                    self.paper.portfolio = self.portfolio
                    self.copy = CopyBook.from_dict(copy_saved)
                    self.copy.restore_pending(self.ledger.load_copy_pending(self.mode))
                    self._merge_inbox_seen()
                    for event_id in self.ledger.applied_events(self.mode):
                        self.copy.mark_applied(event_id)
                    # Resolution flags may have been changed before the failed commit.
                    for slug, win in self.windows.items():
                        restored_book = self.portfolio.markets.get(slug)
                        win.resolved = bool(restored_book and restored_book.resolved)
                        if not win.resolved:
                            win.reported = False
                raise
            except Exception as exc:  # noqa: BLE001
                job.attempts += 1
                self._note_once(
                    f"copy:{job.event_id[:16]}", "ERROR",
                    f"Копирование {job.slug} {job.side}: {exc}", 15,
                )
                if job.attempts >= int(self.cfg.copy_max_attempts):
                    await self._skip_copy(job, f"error: {exc}", self._clock())
            if job.done:
                finished_at = self._clock()
                self._copy_detection_lag = max(0.0, job.detected_at - job.trade_ts) if job.trade_ts else 0.0
                self._copy_execution_lag = max(0.0, finished_at - job.detected_at)
                self._copy_last_lag = max(0.0, finished_at - job.trade_ts) if job.trade_ts else 0.0
                self._copy_dirty = True
                # Portfolio state is small and must survive a crash between
                # events. Seen-id history is flushed less often.
                self._persist(copy=False)
            if time.monotonic() - started > 5.0:
                self._note_once(
                    "copy-slow", "ERROR",
                    f"Медленное исполнение копии {job.slug}: {time.monotonic() - started:.1f} с",
                    30,
                )
        await self._flush_aggregates(self._clock())
        self.copy.prune()
        self._book_cache = {
            token: item for token, item in self._book_cache.items()
            if time.monotonic() - item[2] <= 5.0
        }
        self._persist(copy=True)

    async def _execute_copy(self, job, now: float) -> None:
        if job.done:
            return
        # A deployment may restore jobs observed by an older, broader build.
        # Re-check the active allowlist before any metadata/book request or fill.
        # Closing and settlement events remain allowed outside the new-entry scope.
        if not copy_event_in_scope(
            job.slug, job.kind, job.side,
            getattr(self.cfg, "enabled_assets", None),
            getattr(self.cfg, "copy_slug_prefixes", None),
        ):
            await self._skip_copy(job, "asset scope (restored pending event)", now)
            return
        if self.copy.was_applied(job.event_id) or self.aggregator.holds(job.event_id):
            # The fill landed before a restart but the job row survived. Never
            # apply the same wallet event twice.
            job.done = True
            return
        # Keep the wallet's order: a pending small-trade bucket on the other
        # side of this token (or any bucket of a market being merged/redeemed)
        # is settled before this event moves inventory.
        for bucket in self.aggregator.conflicting(
            token_id=job.token_id, slug=job.slug, kind=job.kind, side=job.side,
        ):
            await self._execute_aggregate(
                bucket, now, final=True,
                final_reason=("superseded by wallet settlement" if job.kind in ("MERGE", "REDEEM", "SPLIT")
                              else "superseded by opposite wallet action"),
            )
        # Ask the book and the metadata at the same time. Two sequential
        # round trips would put the fill a full RTT behind the wallet for no
        # reason: the token id is already in the wallet row.
        if (
            job.kind == "TRADE" and job.token_id
            and int(getattr(self.cfg, "copy_exec_latency_ms", 0)) == 0
            and self._cached_book(job.token_id) is None
        ):
            self._book_task(job.token_id)
        window = await self._ensure_window(
            job.slug,
            condition_id=job.condition_id,
            token_id=job.token_id,
            outcome=job.outcome,
        )
        if window is None:
            job.attempts += 1
            if job.attempts < int(self.cfg.copy_max_attempts):
                return
            # Both metadata sources are silent. The wallet row still has the
            # token id, so a degraded window keeps the copy moving.
            window = self._fallback_window(job)
            self.windows.setdefault(job.slug, window)
            self._note(
                "ERROR",
                f"Нет метаданных {job.slug}; копирую по строке кошелька.",
            )
        if window is not None and job.outcome:
            # The wallet row and Gamma can spell the same outcome differently
            # ("YES" vs "Yes"). The window's spelling is canonical: a position
            # stored under a different key would not be found at settlement.
            name = ""
            if job.token_id:
                for candidate, token in window.tokens.items():
                    if token and token == job.token_id:
                        name = candidate
                        break
            if not name:
                for candidate in window.tokens:
                    if candidate.lower() == job.outcome.lower():
                        name = candidate
                        break
            if name:
                job.outcome = name
        scale = await self._copy_scale(self._clock())
        if scale is None:
            # Auto-scale depends on a public portfolio-value request. A
            # transient failure must not consume the event.
            if self.cfg.copy_scale_auto and self.cfg.copy_size_mode in ("scale", "adaptive"):
                return
            await self._skip_copy(job, "scale unknown", now)
            return
        # The shadow ledger models wallet events independently of our
        # execution filters. _skip_copy also calls this for paused/expired jobs.
        self._shadow_event(job, scale)
        if job.kind == "REDEEM":
            await self._mirror_redeem(job, now, scale, window)
            return
        if job.kind in ("MERGE", "SPLIT"):
            await self._mirror_inventory(job, now, scale, window)
            return
        if job.kind != "TRADE":
            await self._skip_copy(job, f"unsupported {job.kind}", now, scale=scale)
            return
        await self._mirror_trade(job, now, scale, window)
        if job.done:
            # The position must survive a crash between the fill and the end
            # of the tick. The portfolio blob is small; the seen-id list is
            # what gets the slower cadence.
            self._persist(copy=False)

    # ---- small-trade aggregation ------------------------------------------

    def _can_aggregate(self, job) -> bool:
        return (
            bool(getattr(self.cfg, "copy_aggregate", False))
            and self.cfg.copy_size_mode in ("adaptive", "scale")
            and job.kind == "TRADE" and job.side in ("BUY", "SELL") and bool(job.token_id)
        )

    def _save_aggregation(self, fates: dict[str, tuple[str, str, str]]) -> None:
        self.ledger.save_aggregation(
            self.mode, self.aggregator.to_list(), self.copy.pending_rows(), fates,
        )

    async def _aggregate_job(self, job, scale: Decimal, now: float) -> None:
        """Move a below-minimum event into a compatible bucket (durably)."""
        bucket = self.aggregator.add(
            job=job, scale=scale, mode=self.cfg.copy_size_mode,
            band=D(str(getattr(self.cfg, "copy_agg_price_band", 0.03))),
            max_events=int(getattr(self.cfg, "copy_agg_max_events", 50)),
            now=self._clock(),
        )
        job.done = True
        self.copy.bump("aggregated")
        try:
            self._save_aggregation({job.event_id: ("QUEUED", "waiting to combine with similar small trades", bucket.batch_id)})
        except Exception:
            # Not durable: undo so the event stays in the normal queue.
            for member in list(bucket.members):
                if member.event_id == job.event_id:
                    bucket.members.remove(member)
            if not bucket.members:
                self.aggregator.remove(bucket)
            job.done = False
            raise
        log.info(
            "AGGREGATE %s %s %s id=%s → %s (%d events, target %s)",
            job.slug, job.side, job.outcome, job.event_id[-12:], bucket.batch_id,
            len(bucket.members), bucket.total(),
        )

    async def _flush_aggregates(self, now: float) -> None:
        window_s = float(getattr(self.cfg, "copy_agg_window_s", 30.0))
        for bucket in list(self.aggregator.buckets):
            expired = now - bucket.opened_at >= window_s
            full = len(bucket.members) >= int(getattr(self.cfg, "copy_agg_max_events", 50))
            try:
                await self._execute_aggregate(
                    bucket, now, final=expired or full,
                    final_reason="aggregate below minimum after "
                    + (f"{len(bucket.members)} events" if full else f"{window_s:g}s"),
                )
            except asyncio.CancelledError:
                raise
            except sqlite3.Error:
                raise
            except Exception as exc:  # noqa: BLE001
                bucket.attempts += 1
                self._note_once(f"agg:{bucket.batch_id}", "ERROR", f"Объединение мелких сделок {bucket.slug}: {exc}", 15)
                if bucket.attempts >= int(self.cfg.copy_max_attempts):
                    await self._finish_bucket(bucket, now, skip_reason=f"error: {exc}")

    async def _execute_aggregate(self, bucket: AggBucket, now: float, *, final: bool,
                                 final_reason: str) -> bool:
        """Try to execute a bucket. Returns True when the bucket is finished."""
        if bucket not in self.aggregator.buckets:
            return True
        window = self.windows.get(bucket.slug)
        if window is None:
            window = await self._ensure_window(
                bucket.slug, condition_id=bucket.condition_id, token_id=bucket.token_id,
                outcome=bucket.outcome,
            )
        if window is None:
            if final:
                await self._finish_bucket(bucket, now, skip_reason="window unknown")
                return True
            return False
        clock = self._clock()
        if self.paused or self.halt_reason:
            await self._finish_bucket(bucket, now, skip_reason="paused" if self.paused else self.halt_reason)
            return True
        if window.end_ts > 0 and clock >= window.end_ts + float(self.cfg.copy_late_grace_s):
            await self._finish_bucket(bucket, now, skip_reason="market closed")
            return True
        max_age = float(getattr(self.cfg, "copy_max_event_age_s", 0) or 0)
        if max_age > 0:
            stale = [m for m in bucket.members if m.trade_ts and clock - m.trade_ts > max_age]
            if stale:
                await self._finish_bucket(bucket, now, skip_reason="stale event", only=stale)
                if bucket not in self.aggregator.buckets:
                    return True
        min_shares = max(window.min_shares, D("0.01"))
        desired = floor_to_step(bucket.total(), D("0.01"))
        want = desired
        if bucket.side == "SELL":
            want = min(desired, floor_to_step(self._held_shares(bucket.slug, bucket.outcome), D("0.01")))
            if want <= 0 and self._held_shares(bucket.slug, bucket.outcome) <= 0:
                await self._finish_bucket(bucket, now, skip_reason="no inventory")
                return True
        if want < min_shares:
            if final:
                await self._finish_bucket(bucket, now, skip_reason=final_reason)
                return True
            return False
        try:
            bids, asks = await self._book_for(bucket.token_id)
        except OrderBookNotFound as exc:
            await self._finish_bucket(bucket, now, skip_reason=str(exc))
            return True
        if not bids and not asks:
            if final:
                await self._finish_bucket(bucket, now, skip_reason="empty book")
                return True
            return False
        taken, why = walk_book(
            bucket.side, bids, asks, want, bucket.limit_reference(), D(str(self.cfg.copy_max_slip)),
        )
        if not taken:
            await self._finish_bucket(bucket, now, skip_reason=why or "book worse than wallet")
            return True
        quality = self._book_quality_reason(bucket.token_id, bids, asks)
        if quality:
            await self._finish_bucket(bucket, now, skip_reason=quality)
            return True
        fee_rate, fee_exp = window.fee_rate, window.fee_exponent
        note = ""
        if bucket.side == "BUY":
            fee = fee_for_lifts(taken, fee_rate, fee_exp)
            cost = sum((usdc(px * sz) for px, sz in taken), _ZERO)
            budget = self._buy_budget(bucket.slug)
            if usdc(cost + fee) > budget.amount + Decimal("0.0000005"):
                clipped = clip_levels(taken, budget.amount, fee_rate, fee_exp)
                if sum((sz for _px, sz in clipped), _ZERO) < min_shares:
                    await self._finish_bucket(bucket, now, skip_reason=budget.binding)
                    return True
                taken = clipped
                note = f"capped by {budget.binding}"
        applied: list[tuple[Decimal, Decimal]] = []
        detail_fills: list[dict] = []
        applied_fee = _ZERO
        fill_error = ""
        with self.portfolio.source(bucket.batch_id):
            for index, (px, sz) in enumerate(taken):
                level_fee = fee_for_lifts([(px, sz)], fee_rate, fee_exp)
                kwargs = dict(slug=window.slug, condition_id=window.condition_id,
                              asset=window.asset, timeframe=window.timeframe,
                              outcome=bucket.outcome, shares=sz, price=px, fee=level_fee)
                try:
                    if bucket.side == "SELL":
                        self.portfolio.sell_fill(**kwargs)
                    else:
                        self.portfolio.buy_fill(**kwargs, order_id=f"{bucket.batch_id}-{index}")
                except ValueError as exc:
                    fill_error = str(exc)
                    break
                applied.append((px, sz))
                applied_fee += level_fee
                detail_fills.append({
                    "ts": time.time(), "mode": self.mode, "slug": window.slug,
                    "condition_id": window.condition_id, "asset": window.asset,
                    "timeframe": window.timeframe, "outcome": bucket.outcome, "role": "TAKER",
                    "shares": str(sz), "price": str(px), "notional": str(usdc(sz * px)),
                    "fee": str(level_fee), "order_id": bucket.batch_id,
                    "placed_at": str(bucket.opened_at), "queue_ahead": "",
                    "book": json.dumps({"batch_id": bucket.batch_id,
                                        "members": [m.event_id for m in bucket.members]}),
                })
        if not applied:
            await self._finish_bucket(bucket, now, skip_reason=fill_error or "fill rejected")
            return True
        self._consume_cached_book(bucket.token_id, bucket.side, applied)
        best_bid = max((px for px, _sz in parse_levels(bids)), default=None)
        if best_bid is not None:
            self._set_mark(bucket.slug, bucket.outcome, best_bid)
        got = sum((sz for _px, sz in applied), _ZERO)
        partial = bool(note) or bool(fill_error) or got + Decimal("0.000001") < desired
        reasons = [r for r in (note, f"fill rejected: {fill_error}" if fill_error else "") if r]
        if not reasons and got + Decimal("0.000001") < desired:
            reasons.append("book shorter than the scaled size" if bucket.side == "BUY" else "capped at holdings")
        await self._finish_bucket(
            bucket, now, levels=applied, fee=applied_fee, partial=partial,
            note="; ".join(reasons), detail_fills=detail_fills,
        )
        return True

    async def _finish_bucket(self, bucket: AggBucket, now: float, *, skip_reason: str = "",
                             only: list | None = None, levels: list | None = None,
                             fee: Decimal = _ZERO, partial: bool = False, note: str = "",
                             detail_fills: list | None = None) -> None:
        """Write one ledger row per member and the bucket's removal in one transaction."""
        members = list(only) if only is not None else list(bucket.members)
        if not members:
            return
        levels = levels or []
        got = sum((sz for _px, sz in levels), _ZERO)
        cost = sum((usdc(px * sz) for px, sz in levels), _ZERO)
        shares_split = allocate([m.target for m in members], got, cost, fee) if levels else []
        size = len(bucket.members)
        rows: list[dict] = []
        fates: dict[str, tuple[str, str, str]] = {}
        finished_at = float(now)
        for index, member in enumerate(members):
            if levels:
                m_shares, m_cost, m_fee = shares_split[index]
                status = "PARTIAL" if partial else "FILLED"
                reason = f"aggregated {bucket.batch_id} ({size} events)" + (f"; {note}" if note else "")
                our_price = (m_cost / m_shares) if m_shares > 0 else _ZERO
                if m_shares <= 0:
                    status = "SKIPPED"
                    reason = f"aggregated {bucket.batch_id}: share rounded to zero"
            else:
                m_shares = m_cost = m_fee = _ZERO
                our_price = _ZERO
                status = "SKIPPED"
                reason = skip_reason or "aggregate not executed"
            detection = max(0.0, member.detected_at - member.trade_ts) if member.trade_ts else 0.0
            self._copy_latency_samples.append({
                "detection": detection,
                "execution": max(0.0, finished_at - member.detected_at),
                "total": max(0.0, finished_at - member.trade_ts) if member.trade_ts else 0.0,
            })
            rows.append({
                "slug": bucket.slug, "tx": member.tx, "event_id": member.event_id,
                "wallet_ts": member.trade_ts, "detected_at": member.detected_at,
                "lag_s": detection, "execution_at": finished_at,
                "execution_lag_s": max(0.0, finished_at - member.detected_at),
                "total_lag_s": max(0.0, finished_at - member.trade_ts) if member.trade_ts else 0.0,
                "side": bucket.side, "outcome": bucket.outcome,
                "wallet_size": member.wallet_size, "wallet_price": member.wallet_price,
                "scale": member.scale, "scaled_size": member.target,
                "carry": member.target - m_shares, "status": status, "reason": reason,
                "our_size": m_shares, "our_price": our_price, "fee": m_fee,
                "slippage": slippage(bucket.side, our_price, member.wallet_price) if m_shares > 0 else _ZERO,
                "levels": json.dumps([[str(px), str(sz)] for px, sz in levels]),
            })
            fates[member.event_id] = (
                {"FILLED": "EXECUTED", "PARTIAL": "PARTIAL"}.get(status, "FAILED" if reason.startswith("error:") else "SKIPPED"),
                reason, bucket.batch_id,
            )
        if len(self._copy_latency_samples) > 1000:
            del self._copy_latency_samples[:-1000]
        remaining = [m for m in bucket.members if m not in members]
        before = list(bucket.members)
        bucket.members = remaining
        if not remaining:
            self.aggregator.remove(bucket)
        checkpoint = {
            f"portfolio:{self.mode}": self._portfolio_blob(),
            f"copy_pending:{self.mode}:{self.cfg.copy_wallet.lower()}": self.copy.pending_rows(),
            f"copy_agg:{self.mode}:{self.cfg.copy_wallet.lower()}": self.aggregator.to_list(),
        }
        entries = self.portfolio.take_journal()
        last = rows[-1]
        try:
            self.ledger.record_copy(
                mode=self.mode, journal=entries, extra_rows=rows[:-1], member_fates=fates,
                checkpoint=checkpoint, detail_fills=detail_fills or [], **last,
            )
        except Exception:
            self.portfolio.restore_journal(entries)
            bucket.members = before
            if bucket not in self.aggregator.buckets:
                self.aggregator.buckets.append(bucket)
            raise
        for row in rows:
            if row["status"] in ("FILLED", "PARTIAL"):
                self.copy.mark_applied(row["event_id"])
                self.copy.bump("partial" if row["status"] == "PARTIAL" else "filled")
            else:
                self.copy.bump("skipped")
        self._copy_dirty = True
        if levels:
            asset, timeframe = _asset_timeframe(bucket.slug)
            direction = "ПОКУПКА" if bucket.side == "BUY" else "ПРОДАЖА"
            word = "СКОПИРОВАНО (объединено)" if not partial else "СКОПИРОВАНО ЧАСТИЧНО (объединено)"
            self._note(
                "INFO",
                f"{word} · {direction} {bucket.outcome} {asset} {timeframe} · {got} шт. × "
                f"{(cost / got).quantize(Decimal('0.0001')) if got else 0} = ${cost} · "
                f"{len(members)} мелких сделок кошелька · комиссия ${usdc(fee)}",
                notify=bool(getattr(self.cfg, "notify_fills", True)),
            )
        else:
            self._note_once(
                f"agg-skip:{bucket.batch_id}:{skip_reason}", "INFO",
                f"SKIPPED {bucket.slug} {bucket.side} {bucket.outcome} {len(members)} мелких сделок "
                f"({bucket.batch_id}): {skip_reason}", 10,
            )

    def _within_copy_band(self, job, window: Window | None) -> str:
        """Empty when this event may be copied; otherwise the skip reason."""
        if job.kind == "TRADE":
            low = D(str(self.cfg.copy_min_price))
            high = D(str(self.cfg.copy_max_price))
            if job.wallet_price < low or job.wallet_price > high:
                return "price band"
        if job.kind == "TRADE" and window is not None and window.start_ts > 0:
            elapsed = self._clock() - window.start_ts
            if self.cfg.copy_min_t and elapsed < float(self.cfg.copy_min_t):
                return "window not open"
            if self.cfg.copy_max_t and elapsed > float(self.cfg.copy_max_t):
                return "window time passed"
        if job.kind == "TRADE" and int(self.cfg.copy_max_per_window or 0) > 0:
            if self.copy.per_window.get(job.slug, 0) >= int(self.cfg.copy_max_per_window):
                return "window event limit"
        return ""

    async def _mirror_trade(self, job, now: float, scale: Decimal, window: Window | None) -> None:
        if window is None:
            await self._skip_copy(job, "window unknown", now, scale=scale)
            return
        reason = self._within_copy_band(job, window)
        if reason:
            await self._skip_copy(job, reason, now, scale=scale)
            return
        max_age = float(getattr(self.cfg, "copy_max_event_age_s", 0) or 0)
        if max_age > 0 and job.trade_ts and self._clock() - job.trade_ts > max_age:
            await self._skip_copy(job, "stale event", now, scale=scale)
            return
        # Resolved markets no longer have a CLOB order book (the API returns
        # 404). Reject stale prints before spending a network round trip; the
        # same condition is checked again after the book await for race safety.
        if (
            window.end_ts > 0
            and self._clock() >= window.end_ts + float(self.cfg.copy_late_grace_s)
        ):
            await self._skip_copy(job, "market closed", now, scale=scale)
            return
        min_shares = window.min_shares
        fee_rate = window.fee_rate
        fee_exp = window.fee_exponent
        if not job.token_id:
            await self._skip_copy(job, "missing token", now, scale=scale)
            return
        key = self._copy_size_key(job, scale)
        desired, carry = self._size_once(job, scale, key, min_shares)
        if desired <= 0:
            if self._can_aggregate(job):
                if job.side == "SELL" and self._held_shares(job.slug, job.outcome) <= 0:
                    await self._record_copy(
                        job, now, scale, status="SKIPPED", reason="no inventory",
                        scaled=job.wallet_size * scale, carry=carry,
                    )
                    job.done = True
                    return
                await self._aggregate_job(job, scale, now)
                return
            await self._record_copy(
                job, now, scale, status="SKIPPED", reason="below minimum",
                scaled=job.wallet_size * scale, carry=carry,
            )
            job.done = True
            return
        if job.side == "SELL":
            held = self._held_shares(job.slug, job.outcome)
            if held <= 0:
                await self._record_copy(
                    job, now, scale, status="SKIPPED", reason="no inventory",
                    scaled=desired, carry=carry,
                )
                job.done = True
                return
            want = min(desired, held)
        else:
            want = desired
        if self.cfg.copy_size_mode == "exact" and want < desired:
            await self._record_copy(
                job, now, scale, status="SKIPPED",
                reason="insufficient inventory for exact copy",
                scaled=desired, carry=carry,
            )
            job.done = True
            return
        try:
            latency_ms = int(getattr(self.cfg, "copy_exec_latency_ms", 0) or 0)
            if latency_ms > 0:
                # Do not use the signal-time prefetch: after the configured
                # delay request a new public CLOB snapshot for simulated send time.
                await asyncio.sleep(latency_ms / 1000.0)
                self._book_cache.pop(job.token_id, None)
                bids, asks = await self._book(job.token_id)
                self._book_cache[job.token_id] = (bids, asks, time.monotonic())
            else:
                bids, asks = await self._book_for(job.token_id)
        except OrderBookNotFound as exc:
            # A 404 is a token/book lookup failure, not a transient network
            # timeout. Retrying the same event five times only adds latency.
            await self._record_copy(
                job, now, scale, status="SKIPPED", reason=str(exc),
                scaled=desired, carry=carry,
            )
            job.done = True
            return
        execution_now = self._clock()
        self._refresh_halt()
        if self.paused or self.halt_reason:
            reason = "paused" if self.paused else self.halt_reason
            await self._skip_copy(job, reason, execution_now, scale=scale)
            return
        if (
            window.end_ts > 0
            and execution_now >= window.end_ts + float(self.cfg.copy_late_grace_s)
        ):
            await self._skip_copy(job, "market closed", execution_now, scale=scale)
            return
        if not bids and not asks:
            end = window.end_ts or _window_end(job.slug)
            if end and execution_now > end + 30:
                await self._skip_copy(job, "empty book", execution_now, scale=scale)
            return
        meta_min = self._book_min_shares(job.token_id)
        if meta_min is not None and meta_min > 0:
            window.min_shares = meta_min
        # Re-read inventory after the network await. A concurrent resolution
        # may have settled this window meanwhile.
        if job.side == "SELL":
            held = self._held_shares(job.slug, job.outcome)
            if self.cfg.copy_size_mode == "exact" and held < desired:
                await self._record_copy(
                    job, now, scale, status="SKIPPED",
                    reason="insufficient inventory for exact copy after book refresh",
                    scaled=desired, carry=carry,
                )
                job.done = True
                return
            want = desired if self.cfg.copy_size_mode == "exact" else min(want, held)
            if want <= 0:
                await self._record_copy(
                    job, now, scale, status="SKIPPED", reason="no inventory",
                    scaled=desired, carry=carry,
                )
                job.done = True
                return
        taken, why = walk_book(
            job.side, bids, asks, want, job.wallet_price, D(str(self.cfg.copy_max_slip)),
        )
        if not taken:
            await self._record_copy(
                job, now, scale, status="SKIPPED", reason=why or "book worse than wallet",
                scaled=desired, carry=carry,
            )
            job.done = True
            return
        # Only a book that could fill this copy is judged on quality, so a
        # worse-than-slip book keeps its more specific reason.
        quality = self._book_quality_reason(job.token_id, bids, asks)
        if quality:
            await self._record_copy(
                job, now, scale, status="SKIPPED", reason=quality,
                scaled=desired, carry=carry,
            )
            job.done = True
            return
        available = sum((sz for _px, sz in taken), _ZERO)
        if self.cfg.copy_size_mode == "exact" and available < desired:
            await self._record_copy(
                job, now, scale, status="SKIPPED",
                reason="insufficient book liquidity for exact copy",
                scaled=desired, carry=carry,
            )
            job.done = True
            return
        fee = fee_for_lifts(taken, fee_rate, fee_exp)
        cost = sum((usdc(px * sz) for px, sz in taken), _ZERO)
        limit_note = ""
        blocked = self.halt_reason or ""
        if not blocked and job.side == "BUY":
            budget = self._buy_budget(job.slug)
            spend = usdc(cost + fee)
            if spend > budget.amount + Decimal("0.0000005"):
                clipped = (
                    [] if self.cfg.copy_size_mode == "exact"
                    else clip_levels(taken, budget.amount, fee_rate, fee_exp)
                )
                if sum((sz for _px, sz in clipped), _ZERO) < max(window.min_shares, Decimal("0.01")):
                    blocked = budget.binding
                else:
                    taken = clipped
                    limit_note = f"capped by {budget.binding}"
        elif not blocked:
            spend = max(_ZERO, fee - cost)
            if spend > self.portfolio.cash + Decimal("0.0000005"):
                blocked = REASON_CASH
        if blocked:
            await self._record_copy(
                job, now, scale, status="SKIPPED", reason=blocked,
                scaled=desired, carry=self.copy.carry_of(key),
            )
            job.done = True
            return
        # Only the top of the book is kept with the fill. The full ladder can
        # be hundreds of levels and would grow the database for no benefit.
        top_bids = sorted(parse_levels(bids), key=lambda item: item[0], reverse=True)[:20]
        top_asks = sorted(parse_levels(asks), key=lambda item: item[0])[:20]
        snapshot = json.dumps(
            {
                "bids": [{"price": str(px), "size": str(sz)} for px, sz in top_bids],
                "asks": [{"price": str(px), "size": str(sz)} for px, sz in top_asks],
                "taken": [{"price": str(px), "size": str(sz)} for px, sz in taken],
                "wallet_price": str(job.wallet_price),
                "wallet_size": str(job.wallet_size),
                "scale": str(scale),
                "size_mode": self.cfg.copy_size_mode,
                "tx": job.tx,
                "event_id": job.event_id,
                "detected_at": job.detected_at,
            },
            ensure_ascii=False,
        )
        applied: list[tuple[Decimal, Decimal]] = []
        detail_fills: list[dict] = []
        applied_fee = _ZERO
        fill_error = ""
        job.decided_at = self._clock()
        for index, (px, sz) in enumerate(taken):
            level_fee = fee_for_lifts([(px, sz)], fee_rate, fee_exp)
            order_id = f"copy-{(job.event_id or job.tx)[:16]}-{index}"
            try:
                kwargs = dict(slug=window.slug, condition_id=window.condition_id,
                              asset=window.asset, timeframe=window.timeframe, outcome=job.outcome,
                              shares=sz, price=px, fee=level_fee)
                if job.side == "SELL":
                    self.portfolio.sell_fill(**kwargs)
                else:
                    self.portfolio.buy_fill(**kwargs, order_id=order_id)
            except ValueError as exc:
                fill_error = str(exc)
                break
            detail_fills.append({
                "ts": time.time(), "mode": self.mode, "slug": window.slug,
                "condition_id": window.condition_id, "asset": window.asset,
                "timeframe": window.timeframe, "outcome": job.outcome, "role": "TAKER",
                "shares": str(sz), "price": str(px), "notional": str(usdc(sz * px)),
                "fee": str(level_fee), "order_id": order_id, "placed_at": str(job.detected_at),
                "queue_ahead": "", "book": snapshot,
            })
            applied.append((px, sz))
            applied_fee += level_fee
        job.filled_at = self._clock()
        if not applied:
            await self._record_copy(
                job, now, scale, status="SKIPPED",
                reason=fill_error or "fill rejected",
                scaled=desired, carry=carry,
            )
            job.done = True
            return
        self._consume_cached_book(job.token_id, job.side, applied)
        got = sum((sz for _px, sz in applied), _ZERO)
        cost = sum((usdc(px * sz) for px, sz in applied), _ZERO)
        avg = (cost / got) if got else _ZERO
        status = "FILLED"
        notes: list[str] = []
        if fill_error:
            status = "PARTIAL"
            notes.append(f"fill rejected: {fill_error}")
        if job.side == "SELL" and want + Decimal("0.000001") < desired:
            status = "PARTIAL"
            notes.append("capped at holdings")
        if limit_note:
            status = "PARTIAL"
            notes.append(limit_note)
        elif got + Decimal("0.000001") < want:
            status = "PARTIAL"
            notes.append("book shorter than the scaled size")
        best_bid = max((px for px, _sz in parse_levels(bids)), default=None)
        if best_bid is not None:
            self._set_mark(job.slug, job.outcome, best_bid)
        if job.wallet_size > 0 and got < desired - Decimal("0.000001"):
            self.copy.bump("partial")
        else:
            self.copy.bump("filled")
        self.copy.add_window_count(job.slug)
        self.copy.mark_applied(job.event_id)
        await self._record_copy(
            job, now, scale, status=status, reason="; ".join(notes),
            scaled=desired, carry=carry, our_size=got, our_price=avg, fee=applied_fee,
            slip=slippage(job.side, avg, job.wallet_price), levels=applied,
            detail_fills=detail_fills,
        )
        job.done = True

    async def _mirror_inventory(self, job, now: float, scale: Decimal, window: Window | None) -> None:
        """Mirror the wallet's own MERGE/SPLIT with the same number of pairs."""
        mode = self.cfg.copy_size_mode
        if mode == "fixed":
            desired = usdc(D(str(self.cfg.copy_shares)))
            carry = _ZERO
        elif mode == "exact":
            desired = shares_q(D(job.wallet_size))
            carry = _ZERO
        else:
            desired, carry = scale_size(
                job.wallet_size, scale, _ZERO, D(str(self.cfg.min_merge_shares)),
            )
        if desired <= 0 or (mode != "exact" and desired < D("0.01")):
            await self._record_copy(
                job, now, scale, status="SKIPPED", reason="below minimum",
                scaled=job.wallet_size * scale, carry=carry,
            )
            job.done = True
            return
        if job.event_id not in self.copy.sized:
            self.copy.sized[job.event_id] = [str(desired), str(carry)]
        if job.kind == "MERGE":
            book = self.portfolio.markets.get(job.slug)
            # A complete-set merge consumes one share from every outcome.
            # Never infer the pair count from whichever non-zero lot happens
            # to exist: exact mode must have the full requested amount in all
            # outcomes before changing cash or inventory.
            lots = [lot for lot in (book.outcomes.values() if book else []) if lot.shares > 0]
            if self.cfg.copy_size_mode == "exact":
                enough = len(lots) == 2 and all(lot.shares >= desired for lot in lots)
                if not enough:
                    await self._record_copy(
                        job, now, scale, status="SKIPPED",
                        reason="insufficient inventory in every outcome for exact merge",
                        scaled=desired, carry=carry,
                    )
                    job.done = True
                    return
                pairs = desired
            else:
                available = [lot.shares for lot in lots if lot.shares > 0]
                pairs = min([desired, *available]) if available else _ZERO
                if pairs < D(str(self.cfg.min_merge_shares)):
                    await self._record_copy(
                        job, now, scale, status="SKIPPED", reason="not enough to merge",
                        scaled=desired, carry=carry,
                    )
                    job.done = True
                    return
            try:
                pnl = self.portfolio.merge(job.slug, pairs)
            except ValueError as exc:
                await self._record_copy(
                    job, now, scale, status="SKIPPED", reason=str(exc),
                    scaled=desired, carry=carry,
                )
                job.done = True
                return
            detail_merge = {"ts": time.time(), "mode": self.mode, "slug": job.slug,
                            "pairs": str(pairs), "pnl": str(pnl), "tx": job.tx}
            partial = pairs + Decimal("0.000001") < desired
            self.copy.bump("merged")
            self.copy.mark_applied(job.event_id)
            await self._record_copy(
                job, now, scale, status="PARTIAL" if partial else "FILLED",
                reason="inventory shorter than wallet merge" if partial else "",
                scaled=desired, carry=carry, our_size=pairs, our_price=D("1"), detail_merge=detail_merge,
            )
            job.done = True
            return
        # SPLIT mints one Up and one Down per pair for $1.
        cost = usdc(desired)
        blocked = self.halt_reason or ""
        split_note = ""
        if not blocked:
            budget = self._buy_budget(job.slug)
            if cost > budget.amount + Decimal("0.0000005"):
                fit = floor_to_step(budget.amount, D("0.01"))
                if mode == "exact" or fit < D(str(self.cfg.min_merge_shares)):
                    blocked = budget.binding
                else:
                    desired = fit
                    cost = usdc(desired)
                    split_note = f"capped by {budget.binding}"
        if blocked:
            await self._record_copy(
                job, now, scale, status="SKIPPED", reason=blocked,
                scaled=desired, carry=carry,
            )
            job.done = True
            return
        try:
            self.portfolio.split(
                slug=window.slug if window else job.slug,
                condition_id=window.condition_id if window else job.condition_id,
                asset=window.asset if window else _asset_timeframe(job.slug)[0],
                timeframe=window.timeframe if window else _asset_timeframe(job.slug)[1],
                pairs=desired,
                outcomes=tuple(window.tokens) if window is not None and len(window.tokens) == 2 else None,
            )
        except ValueError as exc:
            await self._record_copy(
                job, now, scale, status="SKIPPED", reason=str(exc),
                scaled=desired, carry=carry,
            )
            job.done = True
            return
        self.copy.bump("split")
        self.copy.mark_applied(job.event_id)
        await self._record_copy(
            job, now, scale, status="PARTIAL" if split_note else "FILLED", reason=split_note,
            scaled=desired, carry=carry, our_size=desired, our_price=D("1"),
        )
        job.done = True

    async def _mirror_redeem(self, job, now: float, scale: Decimal, window: Window | None) -> None:
        """Data API v2 reports each redeemed outcome and burned size separately."""
        if not job.payout_known or job.wallet_size <= 0:
            await self._skip_copy(job, "redeem payout or size unknown", now, scale=scale)
            return
        rate = job.payout / job.wallet_size
        if rate < 0 or rate > 1:
            await self._skip_copy(job, "invalid redeem payout", now, scale=scale)
            return
        desired = job.wallet_size * scale
        if self.cfg.copy_size_mode == "exact":
            desired = shares_q(D(job.wallet_size))
        elif self.cfg.copy_size_mode == "fixed":
            desired = floor_to_step(D(str(self.cfg.copy_shares)), D("0.01"))
        book = self.portfolio.markets.get(job.slug)
        held = self._held_shares(job.slug, job.outcome)
        if book is None or desired <= 0:
            await self._skip_copy(job, "no inventory to redeem", now, scale=scale)
            return
        if self.cfg.copy_size_mode == "exact" and held < desired:
            await self._record_copy(
                job, now, scale, status="SKIPPED",
                reason="insufficient inventory for exact redeem",
                scaled=desired, carry=_ZERO,
            )
            job.done = True
            return
        qty = desired if self.cfg.copy_size_mode == "exact" else min(desired, held)
        if qty <= 0:
            await self._skip_copy(job, "no inventory to redeem", now, scale=scale)
            return
        try:
            self.portfolio.redeem_outcome(job.slug, job.outcome, qty, rate, gas=self._gas())
        except ValueError as exc:
            await self._skip_copy(job, str(exc), now, scale=scale)
            return
        if rate == 1:
            book.winner = job.outcome
        if book.closed and str(book.winner or "").strip():
            if window is not None:
                window.resolved = True
                window.reported = True
            previous_payout = sum((D(size) * D(price) for size, price in
                                   self.ledger.copied_redemptions(self.mode, job.slug)), _ZERO)
            detail_resolution = {
                "ts": time.time(), "mode": self.mode, "slug": job.slug,
                "condition_id": window.condition_id if window else job.condition_id,
                "asset": window.asset if window else _asset_timeframe(job.slug)[0],
                "timeframe": window.timeframe if window else _asset_timeframe(job.slug)[1],
                "winner": book.winner, "pnl": str(book.realized), "payout": str(usdc(previous_payout + qty * rate)),
            }
        else:
            # Burning the last losing token does not reveal the market winner.
            # Leave the window unresolved until an official CLOB/Gamma result arrives.
            detail_resolution = None
        partial = qty + Decimal("0.000001") < desired
        self.copy.bump("redeemed")
        self.copy.mark_applied(job.event_id)
        await self._record_copy(
            job, now, scale, status="PARTIAL" if partial else "FILLED",
            reason="inventory shorter than wallet redeem" if partial else "wallet redeem",
            scaled=desired, carry=_ZERO, our_size=qty, our_price=rate, detail_resolution=detail_resolution,
        )
        job.done = True

    def _copy_size_key(self, job, scale: Decimal) -> str:
        """Scope fractional carry to one source event and identical execution terms.

        Independent wallet transactions must never subsidize one another. Keep
        token, side, source event, price and scale in the key. Carry must
        never cross source-event boundaries: otherwise a later fill can be
        enlarged by an earlier fill while the ledger attributes the whole
        execution to only the later event. A future aggregate queue must keep
        per-event attribution explicitly rather than reusing this carry map.
        """
        base = f"{job.token_id}|{job.side}"
        mode = getattr(self.cfg, "copy_size_mode", "scale")
        if mode in ("adaptive", "scale"):
            source = job.event_id or job.tx
            price = format(D(job.wallet_price).normalize(), "f")
            scale_value = format(D(scale).normalize(), "f")
            return f"{base}|mode:{mode}|event:{source}|price:{price}|scale:{scale_value}"
        return f"{base}|event:{job.event_id or job.tx}"

    def _size_once(self, job, scale: Decimal, key: str, min_shares: Decimal) -> tuple[Decimal, Decimal]:
        event_id = job.event_id or job.tx
        mode = getattr(self.cfg, "copy_size_mode", "scale")
        saved = self.copy.sized.get(event_id)
        # Exact-mode sizing is derived only from this source event. Recompute
        # even legacy persisted entries because older builds may have stored
        # an aggregate that included another event's carried remainder.
        if saved and mode != "exact" and len(saved) >= 3 and saved[2] == key:
            return D(saved[0]), D(saved[1])
        if mode == "fixed":
            desired = floor_to_step(D(str(self.cfg.copy_shares)), D("0.01"))
            carry = _ZERO
            if desired < min_shares:
                desired = _ZERO
        elif mode == "exact":
            # Exact mode is per source event. Never combine the remainder of
            # one wallet fill with a later fill: doing so overstates the later
            # event and breaks source-to-copy attribution. Preserve the full
            # six-decimal share quantity; the market's own minimum order size
            # is still enforced independently below.
            desired = shares_q(D(job.wallet_size))
            carry = _ZERO
            self.copy.set_carry(key, _ZERO)
            if desired < min_shares:
                desired = _ZERO
        else:
            desired, carry = scale_size(job.wallet_size, scale, self.copy.carry_of(key), min_shares)
            self.copy.set_carry(key, carry)
        # Persist the sizing scope with the result. Legacy two-field entries
        # are recomputed once so old cross-transaction carry cannot leak forward.
        self.copy.sized[event_id] = [str(desired), str(carry), key]
        return desired, carry

    def _shadow_trade(self, job, exact: Decimal) -> None:
        kind = str(getattr(job, "kind", "TRADE") or "TRADE").upper()
        if kind == "MERGE":
            self.copy.shadow.merge(job.slug, exact)
        elif kind == "SPLIT":
            self.copy.shadow.split(job.slug, exact)
        elif str(getattr(job, "side", "")).upper() == "SELL":
            self.copy.shadow.sell(job.slug, job.outcome, exact, job.wallet_price)
        elif kind == "TRADE":
            self.copy.shadow.buy(job.slug, job.outcome, exact, job.wallet_price)

    def _scale_label(self) -> str:
        mode = getattr(self.cfg, "copy_size_mode", "scale")
        if mode == "exact":
            return "1"
        if mode == "fixed":
            return f"fixed:{self.cfg.copy_shares:g}"
        if self.cfg.copy_scale_auto:
            cached = getattr(self, "_copy_scale_value", None)
            return "auto" if cached is None else str(cached)
        raw = self.cfg.copy_scale if self.cfg.copy_scale is not None else 0.07
        return str(raw)

    def _held_shares(self, slug: str, outcome: str) -> Decimal:
        book = self.portfolio.markets.get(slug)
        if book is None:
            return _ZERO
        lot = book.outcomes.get(outcome)
        return lot.shares if lot is not None else _ZERO

    def _buy_budget(self, slug: str):
        """Dollars a new BUY/SPLIT in ``slug`` may spend under every capital limit."""
        cfg = self.cfg
        equity = self._conservative_sizing_equity()
        book = self.portfolio.markets.get(slug)
        reserve_pct = _ZERO
        if cfg.copy_size_mode == "adaptive":
            utilization = D(str(getattr(cfg, "copy_adaptive_utilization", 0.70)))
            reserve_pct = (D("1") - utilization) * 100
        return buy_budget(
            cash=self.portfolio.cash,
            equity=equity,
            market_cost=book.cost_basis() if book else _ZERO,
            exposure=self.portfolio.exposure_cost() + self.portfolio.reserved,
            reserve_pct=reserve_pct,
            trade_pct=D(str(getattr(cfg, "copy_max_trade_pct", 0) or 0)),
            trade_usd=D(str(getattr(cfg, "copy_max_trade_usd", 0) or 0)),
            market_pct=D(str(getattr(cfg, "copy_max_market_pct", 0) or 0)),
            market_usd=D(str(cfg.copy_window_cap_usd or 0)),
            exposure_pct=D(str(getattr(cfg, "copy_max_exposure_pct", 0) or 0)),
            exposure_usd=D(str(cfg.copy_exposure_cap_usd or 0)),
        )

    def _book_quality_reason(self, token_id: str, bids: list, asks: list) -> str:
        """Empty when the public book is fit to price a copy; else a reason code."""
        max_spread = D(str(getattr(self.cfg, "copy_max_spread", 0) or 0))
        if max_spread > 0:
            spread = spread_of(parse_levels(bids), parse_levels(asks))
            if spread is not None and spread > max_spread:
                return "spread too wide"
        max_age = float(getattr(self.cfg, "copy_max_book_age_s", 0) or 0)
        meta = self._book_meta.get(token_id) or {}
        stamp = meta.get("timestamp")
        if max_age > 0 and stamp not in (None, ""):
            try:
                server_ts = float(stamp)
                if server_ts > 1e11:
                    server_ts /= 1000.0
                received = float(meta.get("received_at") or time.time())
                if received - server_ts > max_age:
                    return "stale book"
            except (TypeError, ValueError):
                pass
        return ""

    def _book_min_shares(self, token_id: str) -> Decimal | None:
        raw = (self._book_meta.get(token_id) or {}).get("min_order_size")
        if raw in (None, ""):
            return None
        try:
            value = D(raw)
        except (ArithmeticError, ValueError, TypeError):
            return None
        return value if value.is_finite() and value > 0 else None

    def _copy_block_reason(self, slug: str, cash_spend: Decimal, added_cost: Decimal) -> str:
        """Compatibility wrapper: the binding limit when ``added_cost`` does not fit."""
        if self.halt_reason:
            return self.halt_reason
        if cash_spend > self.portfolio.cash + Decimal("0.0000005"):
            return REASON_CASH
        if added_cost <= 0:
            return ""
        budget = self._buy_budget(slug)
        if cash_spend > budget.amount + Decimal("0.0000005"):
            return budget.binding
        return ""

    def _shadow_event(self, job, scale: Decimal | None = None) -> None:
        if job.kind not in ("TRADE", "MERGE", "SPLIT", "REDEEM") or self.copy.was_shadowed(job.event_id):
            return
        if job.kind == "REDEEM":
            if job.payout_known and job.wallet_size > 0 and 0 <= job.payout <= job.wallet_size:
                shadow_scale = scale if self.cfg.copy_size_mode in ("scale", "adaptive") and scale is not None else D("1")
                self.copy.shadow.sell(job.slug, job.outcome, job.wallet_size * shadow_scale, job.payout / job.wallet_size)
        else:
            if self.cfg.copy_size_mode not in ("scale", "adaptive"):
                shadow_scale = D("1")
            elif scale is not None:
                shadow_scale = scale
            elif not self.cfg.copy_scale_auto:
                shadow_scale = D(str(self.cfg.copy_scale))
            else:
                # Use today's already measured auto-scale, but never invent one
                # when the wallet-value endpoint has not answered yet.
                cached = getattr(self, "_copy_scale_value", None)
                day = time.strftime("%Y-%m-%d", time.gmtime(self._clock()))
                shadow_scale = cached if cached is not None and getattr(self, "_copy_scale_day", "") == day else None
            if shadow_scale is None:
                return
            self._shadow_trade(job, job.wallet_size * shadow_scale)
        self.copy.mark_shadowed(job.event_id, limit=int(self.cfg.copy_seen_limit))
        self._persist_copy()

    async def _skip_copy(self, job, reason: str, now: float, scale: Decimal | None = None) -> None:
        # Paused/expired jobs bypass _execute_copy; keep their wallet-side
        # shadow accounting complete even though no paper order is attempted.
        self._shadow_event(job, scale)
        job.done = True
        self.copy.bump("skipped")
        await self._record_copy(
            job, now, scale if scale is not None else _ZERO,
            status="SKIPPED", reason=reason, scaled=_ZERO,
            carry=self.copy.carry_of(f"{job.token_id}|{job.side}"),
        )

    async def _record_copy(
        self, job, now: float, scale: Decimal, *,
        status: str, reason: str, scaled: Decimal, carry: Decimal,
        our_size: Decimal = _ZERO, our_price: Decimal = _ZERO,
        fee: Decimal = _ZERO, slip: Decimal = _ZERO,
        levels: list | None = None, detail_fills: list | None = None,
        detail_merge: dict | None = None, detail_resolution: dict | None = None,
    ) -> None:
        detection_lag = max(0.0, job.detected_at - job.trade_ts) if job.trade_ts else 0.0
        execution_lag = max(0.0, float(now) - job.detected_at)
        total_lag = max(0.0, float(now) - job.trade_ts) if job.trade_ts else 0.0
        decided_at = getattr(job, "decided_at", None)
        self._copy_latency_samples.append({
            "detection": detection_lag, "execution": execution_lag, "total": total_lag,
            **({"decision": max(0.0, decided_at - job.detected_at)} if decided_at else {}),
        })
        if len(self._copy_latency_samples) > 1000:
            del self._copy_latency_samples[:-1000]
        # Commit the result and corresponding portfolio/copy snapshots in the
        # same transaction. The completed job must not reappear after restart.
        # The copy blob (seen ids, shadow book) is not rewritten per event:
        # the inbox row and the copies row make this event's fate durable.
        pending = [item for item in self.copy.pending_rows() if item.get("event_id") != job.event_id]
        checkpoint = {
            f"portfolio:{self.mode}": self._portfolio_blob(),
            f"copy_pending:{self.mode}:{self.cfg.copy_wallet.lower()}": pending,
        }
        self._copy_dirty = True
        entries = self.portfolio.take_journal()
        commit_started = time.perf_counter()
        try:
            self._record_copy_row(entries, checkpoint, job, now, scale, status=status, reason=reason,
                                  scaled=scaled, carry=carry, our_size=our_size, our_price=our_price,
                                  fee=fee, slip=slip, levels=levels, detail_fills=detail_fills,
                                  detail_merge=detail_merge, detail_resolution=detail_resolution,
                                  detection_lag=detection_lag, execution_lag=execution_lag,
                                  total_lag=total_lag)
        except Exception:
            self.portfolio.restore_journal(entries)
            self._last_db_error = time.time()
            raise
        self._last_db_ok = time.time()
        self._copy_latency_samples[-1]["commit_ms"] = round((time.perf_counter() - commit_started) * 1000, 3)
        self._after_record_copy(job, status, reason, our_size, our_price, fee, total_lag)

    def _record_copy_row(self, entries, checkpoint, job, now, scale, *, status, reason, scaled, carry,
                         our_size, our_price, fee, slip, levels, detail_fills, detail_merge,
                         detail_resolution, detection_lag, execution_lag, total_lag) -> None:
        fate_status = {"FILLED": "EXECUTED", "PARTIAL": "PARTIAL"}.get(status, "SKIPPED")
        if status == "SKIPPED" and str(reason).startswith("error:"):
            fate_status = "FAILED"
        self.ledger.record_copy(
            journal=entries,
            event_fate=(fate_status, reason, getattr(job, "batch_id", "") or ""),
            checkpoint=checkpoint, detail_fills=detail_fills or [], detail_merge=detail_merge,
            detail_resolution=detail_resolution,
            mode=self.mode, slug=job.slug, tx=job.tx, event_id=job.event_id,
            wallet_ts=job.trade_ts, detected_at=job.detected_at,
            lag_s=detection_lag, execution_at=float(now),
            execution_lag_s=execution_lag, total_lag_s=total_lag,
            side=job.side, outcome=job.outcome,
            decision_at=getattr(job, "decided_at", None), filled_at=getattr(job, "filled_at", None),
            wallet_size=job.wallet_size, wallet_price=job.wallet_price,
            scale=scale, scaled_size=scaled, carry=carry,
            status=status, reason=reason,
            our_size=our_size, our_price=our_price, fee=fee, slippage=slip,
            levels=json.dumps([[str(px), str(sz)] for px, sz in (levels or [])]),
        )

    def _after_record_copy(self, job, status, reason, our_size, our_price, fee, total_lag) -> None:
        if status == "SKIPPED":
            self._note_once(
                f"skip:{job.event_id[:16]}:{reason}", "INFO",
                f"SKIPPED {job.slug} {job.side} {job.outcome} id={job.event_id[-12:]}: {reason}", 10,
            )
        elif job.kind == "TRADE" and status in ("FILLED", "PARTIAL"):
            asset, timeframe = _asset_timeframe(job.slug)
            direction = "ПОКУПКА" if job.side == "BUY" else "ПРОДАЖА"
            outcome = "ВВЕРХ" if job.outcome.lower() in ("up", "yes") else (
                "ВНИЗ" if job.outcome.lower() in ("down", "no") else job.outcome
            )
            notional = usdc(our_size * our_price)
            result_word = "СКОПИРОВАНО" if status == "FILLED" else "СКОПИРОВАНО ЧАСТИЧНО"
            self._note(
                "INFO",
                f"{result_word} · {direction} {outcome} {asset} {timeframe} · "
                f"{our_size} шт. × {our_price} = ${notional} · "
                f"кошелёк {job.wallet_size} шт. × {job.wallet_price} · "
                f"id={job.event_id[-12:]} · задержка {total_lag:.2f} с · комиссия ${fee}",
                notify=bool(getattr(self.cfg, "notify_fills", True)),
            )

    async def _copy_scale(self, now: float) -> Decimal | None:
        if getattr(self.cfg, "copy_size_mode", "scale") in ("exact", "fixed"):
            return D("1")
        if not self.cfg.copy_scale_auto:
            raw = self.cfg.copy_scale if self.cfg.copy_scale is not None else 0.07
            return D(str(raw))
        # Use a conservative lower bound: cash plus only fresh marked lots.
        # Missing/stale marks contribute zero instead of entry-price fallbacks,
        # so the ratio cannot be inflated by an unpriced open position.
        day = time.strftime("%Y-%m-%d", time.gmtime(now))
        cached = getattr(self, "_copy_scale_value", None)
        updated_at = float(getattr(self, "_copy_scale_updated_at", 0.0) or 0.0)
        # Revalue at most every five minutes: this tracks changing capital
        # without adding a wallet-value HTTP request to every copied event.
        # Once the ratio expires, a failed refresh pauses sizing instead of
        # reusing a stale capital ratio.
        if (
            cached is not None
            and getattr(self, "_copy_scale_day", "") == day
            and now >= updated_at
            and now - updated_at < 300.0
        ):
            return cached
        if time.monotonic() < self._copy_scale_retry_at:
            return None
        value = await self._wallet_portfolio_value()
        if value is None or value <= 0:
            self._copy_scale_retry_at = time.monotonic() + 30.0
            # An expired ratio is not safe to reuse: wait for a fresh target
            # wallet value rather than silently sizing with stale capital data.
            return None
        self._copy_scale_retry_at = 0.0
        equity = self._conservative_sizing_equity(now)
        if equity <= 0:
            self._copy_scale_retry_at = time.monotonic() + 30.0
            return None
        if self.cfg.copy_size_mode == "adaptive":
            utilization = D(str(getattr(self.cfg, "copy_adaptive_utilization", 0.70)))
            # Reserve 30% of equity and cap the mirror at the target share size.
            scale = min(D("1"), (equity * utilization) / value)
        else:
            scale = equity / value
        self._copy_scale_value = scale
        self._copy_wallet_value = value
        self._copy_scale_day = day
        self._copy_scale_updated_at = now
        self._note(
            "INFO",
            f"COPY_SCALE={scale:.6f} = капитал ${equity} × "
            f"{self.cfg.copy_adaptive_utilization if self.cfg.copy_size_mode == 'adaptive' else 1.0} "
            f"/ кошелёк ${value}",
        )
        return scale

    @staticmethod
    def _decode_erc20_balance(payload: dict) -> Decimal | None:
        """Decode balanceOf() result for a six-decimal Polygon collateral token."""
        raw = payload.get("result") if isinstance(payload, dict) else None
        if not isinstance(raw, str) or not raw.startswith("0x"):
            return None
        try:
            value = int(raw, 16)
        except (TypeError, ValueError):
            return None
        if value < 0:
            return None
        return D(value) / D("1000000")

    async def _wallet_collateral_balance(self) -> Decimal | None:
        """Read free pUSD collateral held by the target proxy wallet on Polygon.

        Polymarket's current CLOB collateral is the pUSD proxy token. The
        Data API /v2/value endpoint reports marked positions, not free cash,
        so both values are needed for a meaningful wallet-equity denominator.
        """
        if self._session is None or not self.cfg.copy_wallet:
            return None
        rpc_url = str(getattr(self.cfg, "polygon_rpc_url", "") or "").strip()
        if not rpc_url:
            return None
        wallet = self.cfg.copy_wallet.lower()
        if not is_valid_wallet_address(wallet):
            return None
        # ERC-20 balanceOf(address) selector followed by a 32-byte address.
        call_data = "0x70a08231" + wallet[2:].rjust(64, "0")
        request = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "eth_call",
            "params": [
                {
                    "to": "0xC011a7E12a19f7B1f670d46F03B03f3342E82DFB",
                    "data": call_data,
                },
                "latest",
            ],
        }
        try:
            async with self._session.post(rpc_url, json=request) as response:
                if response.status != 200:
                    self._note_once(
                        "wallet-collateral-status", "ERROR",
                        f"Баланс pUSD кошелька: Polygon RPC HTTP {response.status}", 60,
                    )
                    return None
                payload = await response.json(content_type=None)
        except Exception as exc:  # noqa: BLE001
            self._note_once("wallet-collateral-net", "ERROR", f"Баланс pUSD кошелька: {exc}", 60)
            return None
        balance = self._decode_erc20_balance(payload)
        if balance is None:
            self._note_once(
                "wallet-collateral-decode", "ERROR",
                "Не удалось прочитать pUSD-баланс кошелька; ADAPTIVE остановлен до корректной оценки.",
                60,
            )
        return balance

    async def _wallet_portfolio_value(self) -> Decimal | None:
        if self._session is None or not self.cfg.copy_wallet:
            return None
        try:
            async with self._session.get(
                "https://data-api.polymarket.com/v2/value",
                params={"user": self.cfg.copy_wallet, "_": str(int(time.time() * 1000))},
            ) as response:
                if response.status != 200:
                    self._note_once("value-status", "ERROR", f"Стоимость позиций кошелька HTTP {response.status}", 60)
                    return None
                payload = await response.json(content_type=None)
        except Exception as exc:  # noqa: BLE001
            self._note_once("value-net", "ERROR", f"Стоимость позиций кошелька: {exc}", 60)
            return None
        data = payload.get("data") if isinstance(payload, dict) else None
        raw = data.get("value") if isinstance(data, dict) else None
        try:
            position_value = D(raw)
        except (TypeError, ValueError, ArithmeticError):
            return None
        if not position_value.is_finite() or position_value < 0:
            return None
        collateral = await self._wallet_collateral_balance()
        if collateral is None:
            # Do not silently use position-only value as total wallet equity:
            # that would oversize copies when the source wallet has free cash.
            return None
        total = position_value + collateral
        return total if total > 0 else None

    async def _wallet_api_page(self, url: str, params: dict, label: str) -> Any | None:
        """Fetch one Data API page with bounded retry and Retry-After support."""
        if self._session is None:
            return None
        for attempt in range(COPY_API_ATTEMPTS):
            retry_delay = 0.25 * (2 ** attempt)
            try:
                async with self._session.get(url, params=params) as response:
                    if response.status == 200:
                        return await response.json(content_type=None)
                    retryable = response.status == 429 or 500 <= response.status <= 599
                    headers = getattr(response, "headers", {}) or {}
                    retry_after = headers.get("Retry-After")
                    if retry_after:
                        try:
                            retry_delay = min(5.0, max(0.1, float(retry_after)))
                        except (TypeError, ValueError):
                            pass
                    message = f"{label} HTTP {response.status}"
                    if not retryable or attempt + 1 >= COPY_API_ATTEMPTS:
                        self._note_once(f"{label}-{response.status}", "ERROR", message, 20)
                        if response.status == 429:
                            self._copy_backoff_until = time.monotonic() + max(1.0, retry_delay)
                        return None
                    self._note_once(f"{label}-retry", "INFO", f"{message}; повтор", 15)
            except Exception as exc:  # noqa: BLE001
                if attempt + 1 >= COPY_API_ATTEMPTS:
                    self._note_once(f"{label}-net", "ERROR", f"{label}: {exc}", 20)
                    return None
                self._note_once(f"{label}-retry", "INFO", f"{label}: {exc}; повтор", 15)
            await asyncio.sleep(retry_delay * random.uniform(0.8, 1.2))
        return None

    @staticmethod
    def _unique_rows(rows: list[dict]) -> list[dict]:
        seen: set[str] = set()
        unique: list[dict] = []
        for row in rows:
            key = event_key(row)
            if key and key in seen:
                continue
            if key:
                seen.add(key)
            unique.append(row)
        return unique

    @staticmethod
    def _page_rows(payload) -> list[dict]:
        rows = payload.get("data") if isinstance(payload, dict) else payload
        return [row for row in (rows or []) if isinstance(row, dict)] if isinstance(rows, list) else []

    @staticmethod
    def _page_cursor(payload) -> tuple[str, bool]:
        """Return the v2 cursor and its explicit has-more flag."""
        if not isinstance(payload, dict):
            return "", False
        for blob in (payload.get("pagination"), payload):
            if not isinstance(blob, dict):
                continue
            cursor = blob.get("next_cursor") or blob.get("nextCursor") or ""
            more = blob.get("has_more", blob.get("hasMore"))
            if cursor or more is not None:
                return str(cursor or ""), bool(more) if more is not None else bool(cursor)
        return "", False

    async def _wallet_pages(
        self,
        kind: str,
        *,
        seeded: bool,
        seen: set[str],
        taker_only: bool | None = None,
    ) -> list[dict] | None:
        """Read new rows from one wallet feed, tolerant of API shape changes.

        Returns ``None`` only when the first page could not be read at all.
        A failure on page two or later returns the rows already collected:
        losing a whole poll because a deep page timed out would leave a gap
        in the wallet's history.
        """
        if self._session is None:
            return []
        label = "Лента кошелька" if kind == "trades" else "Активность кошелька"
        endpoints = TRADE_ENDPOINTS if kind == "trades" else ACTIVITY_ENDPOINTS
        base = endpoints[0]
        # On the first seeded poll, walk the recent backlog too. Otherwise
        # pages beyond the first are mistaken for fresh trades on the next tick.
        # Walk the backlog only once when establishing the stream baseline.
        # The old condition (seeded OR copy_seed_on_start) kept the 20-page
        # bootstrap enabled forever when COPY_SEED_ON_START=true.
        pages = _wallet_page_limit(
            seeded=seeded, seed_on_start=self.cfg.copy_seed_on_start,
        )
        page_rows: list[dict] = []
        cursor = ""
        first_ok = False
        occurrence_counts: dict[str, int] = {}
        catching_up = bool(self.copy.feed_catchup.get(kind, False))
        saved_cursor = str(self.copy.feed_cursor.get(kind) or "")
        using_saved_cursor = False
        has_more = False
        for page_number in range(pages):
            # Data API /v2/trades can be served from a 300s CloudFront cache.
            # A unique query key is essential: polling every 500ms without it
            # can repeatedly receive stale pages and miss the live wallet tape.
            params = {
                "user": self.cfg.copy_wallet.lower(),
                "limit": "200",
                "_": str(time.time_ns() // 1_000_000),
            }
            if kind == "trades":
                params["taker_only"] = "true" if taker_only else "false"
            if cursor:
                params["cursor"] = cursor
            payload = await self._wallet_api_page(base, params, label)
            if payload is None:
                if not first_ok:
                    return None
                # Keep rows already read and remember that older pages
                # still need draining on a later poll (including after restart).
                self.copy.feed_catchup[kind] = True
                if cursor:
                    self.copy.feed_cursor[kind] = cursor
                self._note_once(
                    f"{kind}-deep-page", "ERROR",
                    f"{label}: страница {page_number + 1} не прочитана, хвост отложен",
                    60,
                )
                return page_rows
            # A 200 error envelope or changed schema is not an empty feed.
            # In particular, never establish a seed from an invalid response.
            raw_rows = payload.get("data") if isinstance(payload, dict) else payload
            if not isinstance(raw_rows, list) or any(not isinstance(item, dict) for item in raw_rows):
                self._note_once(f"{kind}-schema", "ERROR", f"{label}: неверный формат ответа", 30)
                if not first_ok:
                    return None
                self.copy.feed_catchup[kind] = True
                if cursor:
                    self.copy.feed_cursor[kind] = cursor
                return page_rows
            first_ok = True
            page = raw_rows
            next_cursor, has_more = self._page_cursor(payload)
            if not page:
                if has_more and next_cursor and next_cursor != cursor:
                    cursor = next_cursor
                    continue
                if has_more:
                    self.copy.feed_catchup[kind] = True
                    if cursor:
                        self.copy.feed_cursor[kind] = cursor
                    self._note_once(f"{kind}-cursor-missing", "ERROR", f"{label}: пустая страница без следующего курсора", 60)
                else:
                    self.copy.feed_catchup[kind] = False
                    self.copy.feed_cursor.pop(kind, None)
                break
            # Preserve multiplicity when a tx contains byte-for-byte identical
            # fills. The first occurrence retains its legacy event identity.
            for row in page:
                base_event_id = event_key(row)
                occurrence = occurrence_counts.get(base_event_id, 0)
                occurrence_counts[base_event_id] = occurrence + 1
                if occurrence:
                    row["_copy_occurrence"] = occurrence
            known = all(
                (event_key(row) in seen)
                or (str(row.get("transaction_hash") or row.get("transactionHash") or "") in seen)
                for row in page
            )
            if known and catching_up and saved_cursor and not using_saved_cursor:
                # We have already scanned the recent pages in an earlier
                # capped/failed poll. Jump straight to the persisted older page.
                cursor = saved_cursor
                using_saved_cursor = True
                continue
            if known:
                self.copy.feed_catchup[kind] = False
                self.copy.feed_cursor.pop(kind, None)
                break
            fresh = [
                row for row in page
                if event_key(row) not in seen
                and str(row.get("transaction_hash") or row.get("transactionHash") or "") not in seen
            ]
            page_rows.extend(fresh)
            seen.update(key for row in page if (key := event_key(row)))
            if not has_more:
                self.copy.feed_catchup[kind] = False
                self.copy.feed_cursor.pop(kind, None)
                break
            if not next_cursor:
                self.copy.feed_catchup[kind] = True
                self._note_once(
                    f"{kind}-cursor-missing", "ERROR",
                    f"{label}: API сообщил has_more без next_cursor; хвост отложен",
                    60,
                )
                break
            if next_cursor == cursor:
                self.copy.feed_catchup[kind] = True
                self.copy.feed_cursor[kind] = cursor
                self._note_once(f"{kind}-cursor-loop", "ERROR", f"{label}: повторяющийся курсор", 60)
                break
            cursor = next_cursor
        else:
            # The page cap was reached. Persist the next cursor so the next
            # poll can continue beyond already-scanned leading pages.
            self.copy.feed_catchup[kind] = bool(has_more)
            if has_more and next_cursor:
                self.copy.feed_cursor[kind] = next_cursor
        if not first_ok:
            return None
        if self._feed_endpoint.get(kind) != base:
            self._feed_endpoint[kind] = base
            self._note("INFO", f"{label}: используется {base}")
        collected = page_rows
        named = [row for row in collected if wallet_of(row)]
        if collected and not named:
            # The endpoint answered but the rows carry no wallet field, so the
            # anti-counterparty filter would drop everything and the copier
            # would look idle with no explanation.
            self._note_once(
                f"{kind}-no-wallet", "ERROR",
                f"{label}: в строках нет поля кошелька; копирование невозможно",
                60,
            )
        return [row for row in collected if is_target_wallet(row, self.cfg.copy_wallet)]

    async def _fetch_wallet_positions(self) -> list[dict] | None:
        """Fetch a complete, cursor-paginated opening snapshot of wallet positions.

        A partial snapshot is never returned: importing only some pages would
        make later SELL/MERGE/REDEEM events corrupt the opening account state.
        """
        if self._session is None or not is_valid_wallet_address(self.cfg.copy_wallet):
            return None
        rows: list[dict] = []
        cursor = ""
        for page_number in range(100):
            params = {
                "user": self.cfg.copy_wallet.lower(),
                "status": "OPEN",
                "filter_type": "TOKENS",
                "filter_amount": "0.01",
                "include_archived": "true",
                "limit": "1000",
                "_": str(time.time_ns() // 1_000_000),
            }
            if cursor:
                params["cursor"] = cursor
            payload = await self._wallet_api_page(
                POSITIONS_ENDPOINT, params, "Снимок открытых позиций",
            )
            if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
                return None
            page = payload["data"]
            if any(not isinstance(row, dict) for row in page):
                return None
            for row in page:
                wallet = wallet_of(row)
                if not wallet or wallet != self.cfg.copy_wallet.lower():
                    self._note_once(
                        "positions-wallet-mismatch", "ERROR",
                        "Снимок позиций содержит строку без подтверждённого адреса целевого кошелька.",
                        60,
                    )
                    return None
            rows.extend(page)
            next_cursor, has_more = self._page_cursor(payload)
            if not has_more:
                return rows
            if not next_cursor or next_cursor == cursor:
                self._note_once(
                    "positions-cursor", "ERROR",
                    "Снимок позиций неполный: API не вернул новый курсор.",
                    60,
                )
                return None
            cursor = next_cursor
        self._note_once(
            "positions-page-limit", "ERROR",
            "Снимок позиций превышает безопасный лимит страниц; импорт отменён.",
            60,
        )
        return None

    async def _import_wallet_positions(self) -> bool:
        """Import the wallet's current holdings once, at their snapshot value."""
        rows = await self._fetch_wallet_positions()
        if rows is None:
            return False
        position_scale = D("1")
        if rows and self.cfg.copy_size_mode in ("scale", "adaptive"):
            # Seed holdings at the same ratio used for subsequent wallet events.
            # Otherwise an adaptive copier would import a full-size wallet book
            # and later attempt to close only a fraction of those positions.
            scale = await self._copy_scale(time.time())
            if scale is None or scale <= 0:
                self._note_once(
                    "positions-import-scale", "ERROR",
                    "Импорт позиций остановлен: не удалось определить безопасный коэффициент размера.",
                    60,
                )
                return False
            position_scale = scale
        imported = 0
        redeemable_count = 0
        total_value = _ZERO
        redeemed_value = _ZERO
        snapshot_at = time.time()
        watermark_fallback_positions = 0
        parsed: list[tuple[str, str, str, str, str, Decimal, Decimal, float, bool]] = []
        portfolio_before = self.portfolio.to_dict()
        seed_before = dict(self._copy_position_seed_at_by_slug)
        try:
            # Validate the complete snapshot before changing the portfolio.
            for row in rows:
                slug = str(row.get("slug") or "")
                condition_id = str(row.get("condition_id") or "")
                outcome = str(row.get("outcome") or "")
                try:
                    shares = D(row.get("current_size"))
                    value = D(row.get("current_value"))
                except Exception as exc:
                    raise ValueError("position quantity/value is missing") from exc
                if not shares.is_finite() or not value.is_finite() or shares <= 0 or value < 0:
                    raise ValueError("position quantity/value is invalid")
                if not slug or not condition_id or not outcome:
                    raise ValueError("position identity is incomplete")
                shares = shares_q(shares * position_scale)
                value = usdc(value * position_scale)
                if shares <= 0:
                    raise ValueError("position quantity is below six-decimal precision after scaling")
                try:
                    last_event_at = float(row.get("last_event_at") or 0.0)
                except (TypeError, ValueError):
                    last_event_at = 0.0
                if not math.isfinite(last_event_at) or last_event_at <= 0:
                    last_event_at = snapshot_at
                    watermark_fallback_positions += 1
                elif last_event_at > 1e11:
                    last_event_at /= 1000.0
                redeemable_raw = row.get("redeemable")
                redeemable = (
                    redeemable_raw is True
                    or str(redeemable_raw).strip().lower() in ("true", "1", "yes")
                    or str(row.get("status") or "").upper() in ("REDEEMABLE", "REDEEMABLE_LOST")
                )
                asset, timeframe = _asset_timeframe(slug)
                parsed.append((slug, condition_id, asset, timeframe, outcome, shares, value, last_event_at, redeemable))

            settlement_by_slug: dict[str, set[bool]] = {}
            redeemable_windows: dict[str, Window] = {}
            for slug, condition_id, asset, timeframe, _, _, _, _, redeemable in parsed:
                settlement_by_slug.setdefault(slug, set()).add(redeemable)
                if redeemable:
                    existing = redeemable_windows.get(slug)
                    if existing and existing.condition_id != condition_id:
                        raise ValueError(f"redeemable market {slug} has conflicting condition ids")
                    if not existing:
                        redeemable_windows[slug] = Window(
                            slug=slug, asset=asset, timeframe=timeframe,
                            condition_id=condition_id, tokens={}, start_ts=0.0, end_ts=0.0,
                            tick=D("0.01"), min_shares=D("1"),
                            fee_rate=D("0"), fee_exponent=D("1"),
                        )
            if any(len(states) > 1 for states in settlement_by_slug.values()):
                raise ValueError("market has inconsistent redeemable flags across outcomes")

            # A resolved position's payout is binary (1 for the official winner,
            # 0 otherwise). Do not infer settlement from current_value: that field
            # is a mark, not a settlement receipt, and can be stale or malformed.
            settlement_payouts: dict[str, dict[str, Decimal]] = {}
            for slug, window in redeemable_windows.items():
                payouts = await self._official_payouts(window)
                if not payouts:
                    raise ValueError(f"official settlement payouts unavailable for redeemable market {slug}")
                settlement_payouts[slug] = payouts

            # Seed settled holdings at their verified payout value (including
            # split resolutions such as 50/50), not at a potentially stale mark.
            normalized: list[tuple[str, str, str, str, str, Decimal, Decimal, float, bool]] = []
            for slug, condition_id, asset, timeframe, outcome, shares, value, last_event_at, redeemable in parsed:
                if redeemable:
                    payouts = settlement_payouts[slug]
                    payout = payouts.get(outcome.strip())
                    if payout is None:
                        raise ValueError(f"official payout missing outcome {outcome!r} for {slug}")
                    value = usdc(shares * payout)
                normalized.append((slug, condition_id, asset, timeframe, outcome, shares, value, last_event_at, redeemable))
            parsed = normalized

            requested_opening_value = sum((item[6] for item in parsed), _ZERO)
            if requested_opening_value > self.portfolio.cash:
                raise ValueError(
                    f"open positions value {requested_opening_value} exceeds "
                    f"available PAPER bankroll {self.portfolio.cash}"
                )

            # Only mutate after every row, settlement winner and bankroll check passed.
            for slug, condition_id, asset, timeframe, outcome, shares, value, last_event_at, redeemable in parsed:
                self.portfolio.import_open_position(
                    slug=slug, condition_id=condition_id, asset=asset,
                    timeframe=timeframe, outcome=outcome, shares=shares,
                    current_value=value,
                )
                watermark_key = f"{slug}|{outcome}"
                self._copy_position_seed_at_by_slug[watermark_key] = max(
                    self._copy_position_seed_at_by_slug.get(watermark_key, 0.0), last_event_at,
                )
                imported += 1
                total_value += value

            for slug, _, _, _, outcome, shares, value, _, redeemable in parsed:
                if not redeemable:
                    continue
                payout = settlement_payouts[slug].get(outcome.strip())
                if payout is None:
                    raise ValueError(f"official payout missing outcome {outcome!r} for {slug}")
                self.portfolio.redeem_outcome(slug, outcome, shares, payout)
                redeemable_count += 1
                redeemed_value += value
        except Exception as exc:
            # Keep the in-memory PAPER ledger atomic even if a model invariant
            # rejects a row during import or settlement.
            self.portfolio = Portfolio.from_dict(portfolio_before)
            self.paper = PaperBroker(self.portfolio, trade_through=self._trade_through(), latency_s=self._order_latency())
            self._copy_position_seed_at_by_slug = seed_before
            self._note_once(
                "positions-import-invalid", "ERROR",
                f"Импорт позиций отменён из-за неполной/некорректной строки: {exc}",
                60,
            )
            return False
        self._copy_snapshot_at = snapshot_at
        summary = {
            "wallet": self.cfg.copy_wallet.lower(),
            "imported_positions": imported,
            "opening_value_usdc": str(usdc(total_value)),
            "redeemable_positions_settled": redeemable_count,
            "redeemed_value_usdc": str(usdc(redeemed_value)),
            "imported_at": time.time(),
            "basis": "current_value_at_snapshot; pre-snapshot PnL excluded",
            "size_mode": self.cfg.copy_size_mode,
            "size_scale": str(position_scale),
            "watermark_basis": "per_position_last_event_at; snapshot_time_fallback",
            "watermark_fallback_positions": watermark_fallback_positions,
        }
        self.ledger.save_wallet_positions_import(
            self.mode,
            self.cfg.copy_wallet,
            {
                "portfolio": self.portfolio.to_dict(),
                "consecutive_losses": self.consecutive_losses,
                "manual_pause": self.manual_pause,
                "copy": self._copy_state_blob(),
                "copy_position_seed_at_by_slug": self._copy_position_seed_at_by_slug,
                "copy_snapshot_at": self._copy_snapshot_at,
            },
            summary,
            journal=self.portfolio.take_journal(),
        )
        self._note(
            "INFO",
            f"Открытые позиции кошелька импортированы: {imported} шт. · "
            "стоимость снимка $" + str(usdc(total_value)) + " · уже погашено "
            + str(redeemable_count) + " позиций на $" + str(usdc(redeemed_value))
            + " · прошлый PnL исключён из новой истории.",
            notify=True,
        )
        return True

    async def _fetch_wallet_trades(self, taker_only: bool | None = None) -> list[dict] | None:
        """Fetch the complete wallet fill feed exactly once.

        Data API v2's takerOnly=false includes the wallet's maker rows as well
        as its taker rows. Fetching both false and true is redundant and can
        replay a fill twice when the two response shapes produce different
        event fingerprints.
        """
        if self._session is None or not is_valid_wallet_address(self.cfg.copy_wallet):
            return []
        # None means the complete feed. Keep explicit True/False support for
        # callers/tests, but the copier always uses False (all wallet fills).
        if taker_only is None:
            taker_only = False
        return await self._wallet_pages(
            "trades", seeded=self.copy.seeded, seen=set(self.copy._seen),
            taker_only=taker_only,
        )

    async def _fetch_wallet_activity(self) -> list[dict] | None:
        if self._session is None or not is_valid_wallet_address(self.cfg.copy_wallet):
            return []
        return await self._wallet_pages(
            "activity", seeded=self.copy.seeded_activity, seen=set(self.copy._seen),
        )

    def copies_report(self, since: float | None = None, limit: int | None = None) -> dict:
        rows = self.ledger.copies(self.mode, since=since, limit=limit)
        valuation_complete = self._valuation_complete()
        windows = []
        slugs = set(self.copy.shadow.lots) | set(self.copy.shadow.realized)
        for slug in sorted(slugs):
            book = self.portfolio.markets.get(slug)
            our = book.realized if book is not None else _ZERO
            if book is not None and not book.closed:
                for name, lot in book.outcomes.items():
                    if lot.shares <= 0:
                        continue
                    mark = self.marks.get((slug, name), lot.avg_price())
                    our += lot.shares * mark - lot.cost - lot.fees
            windows.append({
                "slug": slug,
                "shadow_pnl": str(self.copy.shadow.window_pnl(slug, self.marks)) if valuation_complete else None,
                "our_pnl": str(usdc(our)) if valuation_complete else None,
            })
        for row in rows:
            row["wallet_tx"] = row.get("tx") or ""
        scale = self._scale_label()
        counters = dict(self.copy.counters)
        return {
            "scale": scale,
            "scale_mode": (
                "exact" if self.cfg.copy_size_mode == "exact"
                else ("fixed" if self.cfg.copy_size_mode == "fixed"
                      else ("adaptive" if self.cfg.copy_size_mode == "adaptive"
                            else ("auto" if self.cfg.copy_scale_auto else "fixed_scale")) )
            ),
            "size_mode": self.cfg.copy_size_mode,
            "slip": str(self.cfg.copy_max_slip),
            "target_wallet": self.cfg.copy_wallet.lower(),
            "scope": list(self.cfg.copy_slug_prefixes),
            "poll_s": self.cfg.copy_poll_s,
            "execution_model": "taker_after_wallet_fill",
            "seeded": bool(self.copy.seeded),
            "activity_seeded": bool(self.copy.seeded_activity),
            "counters": counters,
            "last_lag_s": round(self._copy_last_lag, 3),
            "last_detection_lag_s": round(self._copy_detection_lag, 3),
            "last_execution_lag_s": round(self._copy_execution_lag, 3),
            "shadow_pnl": str(self.copy.shadow.cumulative(self.marks)) if valuation_complete else None,
            "shadow_basis": "since_tracking_started",
            "our_pnl": str(usdc(self.portfolio.equity(self.marks) - self.portfolio.initial_cash)) if valuation_complete else None,
            "valuation_complete": valuation_complete,
            "windows": windows,
            "copies": rows,
        }

    async def _copy_window_maintenance(self, window: Window) -> None:
        """Only what a copier needs: marks for the equity line and settlement.

        There are no resting orders to fill and no ladder to place, so the
        maker tape, queue and merge logic is skipped entirely. On a busy
        wallet that is the difference between two and a dozen API calls per
        second.
        """
        now = self._clock()
        book = self.portfolio.markets.get(window.slug)
        held = book.open_shares() if book is not None else _ZERO
        # Marks only matter for the equity line of an open position. A window
        # the copier skipped entirely needs no book request at all.
        if held > 0 and now - window.marks_at >= 5.0 and window.tokens:
            window.marks_at = now
            for outcome, token in window.tokens.items():
                if self._held_shares(window.slug, outcome) <= 0:
                    continue
                try:
                    bids, asks = await self._book(token)
                except Exception:  # noqa: BLE001
                    continue
                best_bid, _, _ = touch(bids, asks)
                if best_bid is not None:
                    self._set_mark(window.slug, outcome, best_bid)
        # PAPER positions must be settled as soon as the market's official
        # result is confirmed. Waiting for the source wallet's REDEEM event
        # can strand the copied cash indefinitely (or miss the event entirely).
        # _resolve uses the same verified CLOB/Gamma result checks as other
        # strategies and credits only the actual remaining winning shares.
        # Throttle checks: copy mode polls the wallet much faster than market
        # resolution endpoints should be queried.
        if (
            not window.resolved
            and held > 0
            and window.end_ts > 0
            and now >= window.end_ts + 8.0
            and now - window.resolve_at >= 30.0
        ):
            window.resolve_at = now
            await self._resolve(window)
        elif (
            book is not None and held <= 0 and not book.closed and not book.resolved
            and window.end_ts > 0 and now >= window.end_ts + 8.0
        ):
            # Every share was sold/merged before the result: the market's PnL
            # is final. Record it so statistics include it, marked FLAT
            # (closed before settlement; no winner is claimed).
            self.portfolio.close_if_finished(window.slug, ended=True)
            if book.closed:
                window.resolved = True
                window.reported = True
                self.ledger.record_resolution(
                    mode=self.mode, slug=window.slug, condition_id=window.condition_id,
                    asset=window.asset, timeframe=window.timeframe, winner="FLAT",
                    pnl=book.realized, payout="0",
                )
                self._persist(copy=False)
        return

    def buys_view(self, limit: int = 12) -> list[dict[str, Any]]:
        """Bought per market, newest first: shares per side and money spent."""
        rows = self.ledger.conn.execute(
            "SELECT slug, outcome, shares, notional, ts FROM fills WHERE mode = ? AND id > ("
            "  SELECT COALESCE(MAX(id), 0) - 5000 FROM fills) ORDER BY id",
            (self.mode,),
        ).fetchall()
        markets: dict[str, dict[str, Any]] = {}
        for row in rows:
            m = markets.setdefault(row["slug"], {"slug": row["slug"], "Up": _ZERO, "Down": _ZERO,
                                                 "spent": _ZERO, "ts": 0.0})
            m[row["outcome"]] = m.get(row["outcome"], _ZERO) + D(row["shares"])
            m["spent"] += D(row["notional"])
            m["ts"] = max(m["ts"], float(row["ts"]))
        out = sorted(markets.values(), key=lambda m: m["ts"], reverse=True)[:limit]
        for m in out:
            bounds = _slug_bounds(m["slug"])
            m["end"] = bounds[3] if bounds else 0.0
            book = self.portfolio.markets.get(m["slug"])
            m["result"] = (book.realized if book is not None and book.closed else None)
        return out

    async def _on_window(self, window: Window) -> None:
        if self.cfg.strategy == "copy_wallet":
            await self._copy_window_maintenance(window)
            return
        books: dict[str, tuple[list, list]] = {}
        for outcome, token in window.tokens.items():
            if window.seconds_to_end <= 0:
                # A finished market has no order book (CLOB answers 404);
                # only late tape prints, merge and resolution remain.
                break
            try:
                bids, asks = await self._book(token)
            except OrderBookNotFound:
                break
            books[outcome] = (bids, asks)
            best_bid, best_ask, _ = touch(bids, asks)
            if best_bid is not None:
                self._set_mark(window.slug, outcome, best_bid)
            elif best_ask is not None:
                # A live book with sellers but no buyer at all: an almost
                # certain loser. Nobody would pay for these shares, so they
                # are worth $0 right now (fresh, not a stale old bid).
                self._set_mark(window.slug, outcome, _ZERO)
        if self.mode == "live":
            for fill in self.paper.drain_fills(set(window.tokens.values())):
                self._apply_fill(window, fill)
            self.paper.release_after_fills()
        now_tape = time.time()
        if self.mode == "paper":
            if now_tape - window.tape_at >= float(getattr(self.cfg, "tape_poll_s", 2.0)):
                window.tape_at = now_tape
                for fill in await self._paper_prints(window):
                    self._apply_fill(window, fill)
            # Ghost release is local and cheap: run it every tick.
            self.paper.release_expired_ghosts(
                time.time(),
                self.cfg.tape_settle_s,
                settled_tape_ts=window.settled_tape_ts or None,
                token_ids=set(window.tokens.values()),
            )
            self._release_quiet_ghosts(window)
        self._drop_finished_orders(window)

        if window.seconds_to_end <= 0:
            self._last_fair.pop(window.slug, None)
            self._cancel_window(window)
            await self._merge(window)
            if (not window.resolved and window.slug not in self.portfolio.markets
                    and not self._ghosts_for(window)):
                # Never traded in this market: nothing to settle or report, so
                # do not poll the official result (and do not log about it).
                window.resolved = True
                window.reported = True
                return
            # The official result can take minutes; ask at most every 10 s
            # (the quoting loop runs every 0.5 s).
            if (window.seconds_to_end < -8 and not self._ghosts_for(window)
                    and time.time() - window.resolve_at >= 10.0):
                window.resolve_at = time.time()
                await self._resolve(window)
            return

        if self.paused or self.halt_reason or not in_entry_window(window.seconds_from_start, window.seconds_to_end):
            window.plan = {"at": round(window.seconds_from_start, 1), "quotes": 0,
                           "why": "пауза" if self.paused else (self.halt_reason or "вне времени заявок")}
            self._cancel_window(window)
            await self._merge(window)
            return

        from .strategy import SideBook

        sides = []
        for outcome in ("Up", "Down"):
            bids, asks = books.get(outcome, ([], []))
            best_bid, best_ask, bid_size = touch(bids, asks)
            sides.append(SideBook(outcome, best_bid, best_ask, bid_size))
        book = self.portfolio.markets.get(window.slug)
        side_spent = {}
        held_avg = {}
        held_shares = {}
        if book:
            for name, lot in book.outcomes.items():
                side_spent[name] = lot.cost
                held_avg[name] = lot.avg_price()
                held_shares[name] = lot.shares
        # Collateral already locked by this window's own resting bids is still
        # available to those bids: a re-quote cancels them first.
        budget = self._risk_budget(window)
        fair_p: Decimal | None = None
        fair_move = _ZERO
        blocked: set[str] = set()
        if self.spot is not None:
            fq = self._fair(window)
            if fq is not None:
                fair_p = D(str(round(fq.p_up, 4)))
                fair_move = D(str(round(fq.move, 4)))
                self._last_fair[window.slug] = fq.p_up
            else:
                self._last_fair.pop(window.slug, None)
            vol_bps = self._vol_bps(fq)
            limit_bps = float(getattr(self.cfg, "maker_max_vol_bps", 0.0) or 0.0)
            if limit_bps > 0 and vol_bps is not None and vol_bps > limit_bps:
                # BTC is moving fast: resting bids go stale before they can be
                # cancelled and are filled mostly when they are already bad.
                window.plan = {"at": round(window.seconds_from_start, 1), "quotes": 0,
                               "why": f"BTC движется слишком быстро ({vol_bps:.1f} б.п./с > {limit_bps:g})"}
                self._cancel_window(window)
                await self._merge(window)
                return
            blocked = self._against_trend(fq)
            # Fail closed: no price model, no new ladders (hedges still quote).
            allow_open = fair_p is not None
        else:
            allow_open = not self._quiet_phase(window)
        quotes = plan_quotes(
            sides,
            tick=window.tick,
            min_shares=window.min_shares,
            share_step=Decimal("0.01"),
            clip_usd=D(str(self.cfg.order_clip_usd)),
            # Cancelled orders can still be filled by prints from before the
            # cancel (with real money too), so they count against the cap.
            window_spent=budget["window_spent"] + budget["ghost_here"],
            window_cap=D(str(self.cfg.max_window_risk_usd)),
            side_spent=side_spent,
            free_cash=budget["free_cash"],
            total_exposure=budget["total_exposure"],
            exposure_cap=D(str(self.cfg.max_total_exposure_usd)),
            held_avg=held_avg,
            held_shares=held_shares,
            hedge_cap=D(str(self.cfg.pair_sum_hedge)),
            ladder_rungs=self.cfg.ladder_rungs,
            ladder_step=D(str(self.cfg.ladder_step)),
            rung_shares=D(str(self.cfg.rung_shares)),
            allow_open=allow_open,
            fair_up=fair_p,
            min_edge=self._min_edge(),
            hedge_over_fair=D(str(getattr(self.cfg, "maker_hedge_over", 0.0))),
            fair_move=fair_move * D(str(getattr(self.cfg, "maker_move_k", 0.5))),
            step_ahead=bool(getattr(self.cfg, "maker_step_ahead", True)),
            pending_shares=self._ghost_shares(window),
            min_side_fair=max(self._late_cheap_floor(window), self._fav_floor()),
            blocked_sides=blocked,
            pair_check=not self._momo(),
        )
        if quotes:
            why = ""
        elif not books:
            why = "нет стакана"
        elif self.spot is not None and fair_p is None:
            why = "нет оценки модели (цена BTC)"
        elif budget["window_spent"] + budget["ghost_here"] >= D(str(self.cfg.max_window_risk_usd)):
            why = ("лимит на рынок исчерпан" if budget["ghost_here"] <= 0 else
                   f"лимит на рынок: в позициях ${budget['window_spent']:.0f} + снятые заявки ждут "
                   f"подтверждения ленты ${budget['ghost_here']:.0f}")
        elif budget["total_exposure"] >= D(str(self.cfg.max_total_exposure_usd)):
            why = "лимит всех позиций исчерпан"
        elif budget["free_cash"] <= 0:
            why = "нет свободных денег"
        elif self._momo() and fair_p is not None and max(fair_p, 1 - fair_p) < self._fav_floor():
            why = (f"нет явного фаворита: модель {max(fair_p, 1 - fair_p) * 100:.0f}% "
                   f"< {self._fav_floor() * 100:.0f}%")
        elif blocked:
            why = ("BTC резко идёт вниз: на «Вверх» заявок нет" if "Up" in blocked
                   else "BTC резко идёт вверх: на «Вниз» заявок нет")
        else:
            why = "нет перевеса по модели"
        window.plan = {
            "at": round(window.seconds_from_start, 1),
            "fair_up": None if fair_p is None else float(fair_p),
            "move": float(fair_move),
            "touch": {s.outcome: [None if s.best_bid is None else float(s.best_bid),
                                  None if s.best_ask is None else float(s.best_ask)] for s in sides},
            "held": {k: float(v) for k, v in held_shares.items()},
            "spent": float(budget["window_spent"] + budget["ghost_here"]),
            "cost": float(budget["window_spent"]),
            "ghost": float(budget["ghost_here"]),
            "quotes": len(quotes),
            "top": {o: float(max(q.price for q in quotes if q.outcome == o))
                    for o in {q.outcome for q in quotes}},
            "why": why,
        }
        await self._sync_quotes(window, quotes, books)
        await self._merge(window)

    def _fair(self, window: Window, at: float | None = None):
        """Model probability of Up for this window, or None without fresh prices."""
        if self.spot is None or window.end_ts <= 0 or window.start_ts <= 0:
            return None
        if not model_supports(window.asset, window.timeframe):
            # The model, its price feed (BTCUSDT) and its validation cover BTC
            # 5-minute windows only. Anything else gets no price, so no new
            # ladders (fail closed) even if it is enabled by mistake.
            return None
        now = time.time()
        if at is None and not self.spot.healthy(now):
            return None
        return fair_up_model(self.spot.prices, window.start_ts, window.end_ts, now if at is None else at)

    def _order_latency(self) -> float:
        return float(getattr(self.cfg, "maker_order_latency_s", 0.3)) if self.cfg.strategy == "maker_ladder" else 0.0

    def _trade_through(self) -> bool:
        return self.cfg.strategy == "maker_ladder" and bool(getattr(self.cfg, "maker_trade_through", True))

    def _quiet_phase(self, window: Window) -> bool:
        """5m windows: no new favourite ladders in the middle of the window."""
        if window.timeframe != "5m":
            return False
        start = float(getattr(self.cfg, "maker_quiet_from_s", 0) or 0)
        end = float(getattr(self.cfg, "maker_quiet_to_s", 0) or 0)
        return end > start and start <= window.seconds_from_start < end

    async def _sync_quotes(self, window: Window, quotes, books) -> None:
        """Keep queue position: cancel only orders that became unsafe or useless.

        The ladder is anchored to the touch, so a 1¢ move used to cancel and
        re-place every rung. That throws away queue priority (the thing that
        makes a maker profitable) and leaves cancelled orders holding cash
        until the tape catches up. A resting bid now stays while it is still
        within the price range the plan accepts for its outcome; new rungs
        only fill free ladder slots.
        """
        from .books import size_at

        grace = float(getattr(self.cfg, "maker_queue_grace_s", 1.0))
        if grace > 0:
            now_q = time.time()
            for key, order_id in window.orders.items():
                order = self.paper.orders.get(order_id)
                if order is not None:
                    bids_now, _ = books.get(order.outcome, ([], []))
                    self.paper.observe_level(order_id, size_at(bids_now, order.price), now_q, grace)
        wanted = {f"{q.outcome}@{q.price}": q for q in quotes}
        by_outcome: dict[str, list] = {}
        for quote in quotes:
            by_outcome.setdefault(quote.outcome, []).append(quote)
        keep_below = D(str(getattr(self.cfg, "maker_keep_ticks", 3))) * (window.tick if window.tick > 0 else D("0.01"))
        resting_count: dict[str, int] = {}
        for key, order_id in list(window.orders.items()):
            order = self.paper.orders.get(order_id)
            if order is None:
                window.orders.pop(key, None)
                continue
            plan = by_outcome.get(order.outcome) or []
            _, best_ask, _ = touch(*books.get(order.outcome, ([], [])))
            keep = key in wanted or (
                bool(plan)
                # Never above what the plan accepts now (pair cap, band, budget).
                and order.price <= max(q.price for q in plan)
                # Still near the ladder; far below it the order is dead weight.
                and order.price >= min(q.price for q in plan) - keep_below
                and (best_ask is None or order.price < best_ask)
            )
            if keep:
                resting_count[order.outcome] = resting_count.get(order.outcome, 0) + 1
                continue
            await self._cancel_order(order_id)
            window.orders.pop(key, None)
        for key, quote in wanted.items():
            if key in window.orders:
                continue
            if resting_count.get(quote.outcome, 0) >= len(by_outcome.get(quote.outcome, [])):
                continue  # ladder slots for this outcome are already held
            bids, asks = books.get(quote.outcome, ([], []))
            _, best_ask, _ = touch(bids, asks)
            order_id = self.paper.place(
                outcome=quote.outcome,
                token_id=window.tokens[quote.outcome],
                price=quote.price,
                shares=quote.shares,
                best_ask=best_ask,
                bid_size_at_price=size_at(bids, quote.price),
            )
            if order_id:
                window.orders[key] = order_id
                resting_count[quote.outcome] = resting_count.get(quote.outcome, 0) + 1

    def _resting(self, order_id: str) -> Resting | None:
        return self.paper.orders.get(order_id)

    async def _cancel_order(self, order_id: str) -> None:
        self.paper.cancel(order_id)

    def _cancel_window(self, window: Window) -> None:
        for order_id in list(window.orders.values()):
            self.paper.cancel(order_id)
        window.orders.clear()

    def _drop_finished_orders(self, window: Window) -> None:
        for key, order_id in list(window.orders.items()):
            if order_id not in self.paper.orders:
                window.orders.pop(key, None)

    def _apply_fill(
        self, window: Window, fill: Fill, *, persist: bool = True, raise_on_error: bool = False,
    ) -> None:
        try:
            self.portfolio.buy_fill(
                slug=window.slug,
                condition_id=window.condition_id,
                asset=window.asset,
                timeframe=window.timeframe,
                outcome=fill.outcome,
                shares=fill.shares,
                price=fill.price,
                fee=fill.fee,
                order_id=fill.order_id,
            )
        except ValueError as exc:
            self._note("ERROR", f"Филл не записан ({window.slug}): {exc}")
            if raise_on_error:
                raise
            return
        if (
            self.mode in ("paper", "live")
            and fill.order_id not in self.paper.orders
            and fill.order_id not in self.paper.ghosts
        ):
            # Full paper fill: release a rounding remainder of the lock.
            # Live orders are not in the paper book; their lock is reduced by
            # buy_fill and released only when the order is fully matched.
            self.portfolio.unlock(fill.order_id)
        notional = usdc(fill.shares * fill.price)
        model_fair = ""
        if self.spot is not None:
            fq = self._fair(window, at=(fill.trade_ts or time.time()))
            if fq is not None:
                side_p = fq.p_up if fill.outcome == "Up" else 1.0 - fq.p_up
                model_fair = f"{side_p:.4f}"
        self.ledger.record_fill(
            mode=self.mode, slug=window.slug, condition_id=window.condition_id,
            asset=window.asset, timeframe=window.timeframe, outcome=fill.outcome,
            role=fill.role, shares=fill.shares, price=fill.price, notional=notional,
            fee=fill.fee, order_id=fill.order_id,
            placed_at=fill.placed_at, queue_ahead=fill.queue_ahead,
            book=fill.book, model_fair=model_fair,
        )
        side = "Вверх" if fill.outcome == "Up" else "Вниз"
        role = "Мейкер" if fill.role == "MAKER" else "Тейкер"
        self._note(
            "INFO",
            f"{role} · {side} {window.asset} {window.timeframe} · "
            f"{fill.shares} шт по {fill.price} · ${notional} · комиссия ${fill.fee}",
            # One message per maker fill floods the chat (dozens per hour);
            # merges and market results are still notified.
            notify=False,
        )
        if persist:
            self._persist()

    async def _tape_page(self, params: dict, condition_id: str) -> Any | None:
        """One market-tape page with a short retry.

        The public Data API answers HTTP 5xx/429 now and then and succeeds a
        moment later. One quiet retry; only a failure that persists is an
        error (a missed poll is caught up on the next one, nothing is lost).
        """
        last = ""
        for attempt in range(2):
            try:
                async with self._session.get(
                    "https://data-api.polymarket.com/v2/trades", params=params,
                ) as response:
                    if response.status == 200:
                        return await response.json(content_type=None)
                    last = f"HTTP {response.status}"
                    retryable = response.status == 429 or response.status >= 500
            except Exception as exc:  # noqa: BLE001
                last = str(exc) or type(exc).__name__
                retryable = True
            if attempt == 0 and retryable:
                await asyncio.sleep(0.4)
                continue
            break
        self._note_once(
            f"tape-error:{condition_id[:10]}", "ERROR",
            f"Лента сделок рынка не ответила после повтора ({last}) {condition_id[:10]} — "
            "проверка повторится автоматически", 60,
        )
        return None

    async def _fetch_trade_pages(
        self,
        condition_id: str,
        seen: set[str],
        *,
        taker_only: bool,
        stop_older_than: float | None = None,
    ) -> list[dict] | None:
        if self._session is None or not condition_id:
            return []
        collected: list[dict] = []
        cursor = None
        counts: dict[str, int] = {}
        for _page in range(4):
            params = _trade_query(
                condition_id, cursor, int(time.time() * 1000), taker_only=taker_only,
            )
            payload = await self._tape_page(params, condition_id)
            if payload is None:
                return None
            self._last_tape_ok = time.time()
            rows = payload.get("data") if isinstance(payload, dict) else payload
            page = list(rows or [])
            if not page:
                break
            known = False
            # The taker tape is stopped by age instead. A seen-key match there
            # does not line up with full-tape occurrence numbers.
            if stop_older_than is None:
                for row in page:
                    fp = _print_fingerprint(row)
                    n = counts.get(fp, 0)
                    counts[fp] = n + 1
                    if f"{fp}#{n}" in seen:
                        known = True
            collected.extend(page)
            oldest = _oldest_timestamp(page)
            crossed = (
                stop_older_than is not None
                and oldest is not None
                and oldest < stop_older_than
            )
            pagination = payload.get("pagination") if isinstance(payload, dict) else None
            has_more = bool(pagination and pagination.get("has_more"))
            cursor = pagination.get("next_cursor") if isinstance(pagination, dict) else None
            if crossed or known or not has_more or not cursor:
                break
        return collected

    def _absorb_print(self, window: Window, row: dict, *, fill: bool) -> list[Fill]:
        """Fill resting bids from one maker BUY. Seeded rows do not fill."""
        try:
            price = D(row.get("price"))
            size = D(row.get("size"))
        except (TypeError, ValueError, ArithmeticError):
            return []
        token = str(row.get("token_id") or "")
        side = str(row.get("side") or "")
        if side.upper() != "BUY" or size <= 0:
            return []
        if not fill:
            return []
        raw_ts = row.get("timestamp")
        try:
            trade_ts = float(raw_ts) if raw_ts is not None else None
        except (TypeError, ValueError):
            trade_ts = None
        # The tape stamps a trade with its block time: whole seconds, 0.3–1.8 s
        # after the match. A trade matched just before our bid existed could
        # then look like it filled it. The stream knows the exact match time.
        exact = self.stream.match_time(row.get("transaction_hash") or row.get("transactionHash")) if self.stream is not None else None
        if exact is not None:
            return self.paper.on_trade(token, price, size, "BUY", trade_ts=exact, precise=True)
        return self.paper.on_trade(token, price, size, "BUY", trade_ts=trade_ts)

    async def _paper_prints(self, window: Window) -> list[Fill]:
        """Seed once, then fill maker buys that have sat on the tape long enough.

        A taker row often reaches the full tape before takerOnly=true. Classing
        it immediately marks it seen, and the mistake cannot be undone. New
        rows wait in ``window.pending`` for ``tape_settle_s``. Each pass
        rebuilds the maker set from a fresh pair of tapes. Only a row that is
        still a maker BUY after the wait can fill. If the taker tape fails,
        this tick counts nothing and does not seed.
        """
        full = await self._fetch_trade_pages(
            window.condition_id, window.seen_prints, taker_only=False,
        )
        if full is None:
            return []
        oldest_unseen = _oldest_unseen_ts(full, window.seen_prints)
        if oldest_unseen is None:
            taker: list[dict] | None = []
        else:
            taker = await self._fetch_trade_pages(
                window.condition_id,
                window.seen_prints,
                taker_only=True,
                stop_older_than=oldest_unseen,
            )
        if taker is None:
            # Nothing is marked seen: the same prints are counted on the next poll.
            self._note("WARNING", f"Лента сделок временно недоступна — исполнения будут засчитаны "
                                  f"на следующей проверке {window.condition_id[:10]}")
            return []
        self._last_tape_rows = full
        self._warn_if_tape_stale(window, full)
        maker_ids = {id(row) for row in maker_buy_rows(full, taker)}
        numbered = _enumerate_prints(full)
        now = time.time()
        if not window.prints_seeded:
            for key, _row in numbered:
                window.seen_prints.add(key)
            window.prints_seeded = True
            return []
        for key, _row in numbered:
            if key not in window.seen_prints:
                window.pending.setdefault(key, now)
        by_key = {key: row for key, row in numbered}
        settle = float(self.cfg.tape_settle_s)
        fills: list[Fill] = []
        for key, first_seen in list(window.pending.items()):
            if now - first_seen < settle:
                continue
            row = by_key.get(key)
            window.pending.pop(key, None)
            window.seen_prints.add(key)
            if row is not None:
                trade_ts = _row_timestamp(row)
                if trade_ts is not None and trade_ts > window.settled_tape_ts:
                    window.settled_tape_ts = trade_ts
            if row is None or id(row) not in maker_ids:
                continue
            fills.extend(self._absorb_print(window, row, fill=True))
        return fills

    def _warn_if_tape_stale(self, window: Window, rows: list[dict]) -> None:
        """The public tape is cached for about five minutes unless cache-busted."""
        if window.slug in self._stale_tape:
            return
        if window.seconds_from_start < 1 or window.seconds_to_end <= 3:
            return
        newest = 0
        for row in rows:
            try:
                newest = max(newest, int(float(row.get("timestamp") or 0)))
            except (TypeError, ValueError):
                continue
        if newest <= 0:
            return
        age = time.time() - newest
        if age <= 20:
            return
        self._stale_tape.add(window.slug)
        self._note("INFO", f"Лента {window.slug} отстаёт на {int(age)} с")

    async def _merge(self, window: Window) -> Decimal:
        book = self.portfolio.markets.get(window.slug)
        if book is None or book.resolved:
            return _ZERO
        up = book.outcomes.get("Up")
        down = book.outcomes.get("Down")
        if up is None or down is None:
            return _ZERO
        pairs = min(up.shares, down.shares)
        if pairs < D(str(self.cfg.min_merge_shares)):
            return _ZERO
        # Matched shares pay $1 either way. Merging a pair that cost $1 or
        # more only crystallises a loss; leave it for resolution instead.
        if up.shares > 0 and down.shares > 0 and up.avg_price() + down.avg_price() >= Decimal("1"):
            return _ZERO
        gas = self._gas()
        tx = ""
        if self.mode == "live":
            # On-chain merge: run it in the background, book it once confirmed.
            if window.live_merge_task is not None and not window.live_merge_task.done():
                return _ZERO
            if window.live_merge_done is None:
                if pairs < D(str(getattr(self.cfg, "live_min_merge_shares", 5))):
                    return _ZERO
                window.live_merge_task = asyncio.get_running_loop().create_task(
                    self._live_merge(window, pairs))
                return _ZERO
            pairs = min(pairs, window.live_merge_done)
            window.live_merge_done = None
            tx = "onchain"
        try:
            pnl = self.portfolio.merge(window.slug, pairs, gas=gas)
        except ValueError as exc:
            self._note("ERROR", f"MERGE учёт {window.slug}: {exc}")
            return _ZERO
        self.ledger.record_merge(mode=self.mode, slug=window.slug, pairs=pairs, pnl=pnl, tx=tx)
        # Dozens of merges per market flooded the chat; the market's closing
        # message carries the total (it includes every merge).
        self._note("INFO", f"MERGE {pairs} пар · результат ${pnl} · {window.asset} {window.timeframe}")
        self._persist()
        return pnl

    async def _live_merge(self, window: Window, pairs: Decimal) -> None:
        try:
            if await self.paper.merge(window.condition_id, pairs):
                window.live_merge_done = pairs
        except Exception as exc:  # noqa: BLE001
            self._note_once(f"live-merge:{window.slug}", "ERROR", f"MERGE на бирже не прошёл ({window.slug}): {exc}", 60)

    async def _live_redeem(self, window: Window) -> None:
        try:
            if await self.paper.redeem(window.condition_id):
                window.live_redeemed = True
                window.resolve_at = 0.0  # book it on the next pass
        except Exception as exc:  # noqa: BLE001
            self._note_once(f"live-redeem:{window.slug}", "ERROR", f"REDEEM на бирже не прошёл ({window.slug}): {exc}", 60)

    def _set_live_armed(self, value: bool) -> None:
        try:
            self.ledger.set_flag("live_armed", value)
        except Exception as exc:  # noqa: BLE001
            log.warning("live armed flag: %s", exc)

    LIVE_RETRY_S = 60.0

    async def _live_retry_later(self) -> None:
        await asyncio.sleep(self.LIVE_RETRY_S)
        if self.running and self.mode == "live":
            await self._live_start()

    async def _live_start(self) -> None:
        """Connect the real account; any problem keeps it stopped.

        A failed connection (exchange or RPC briefly down during a deploy) is
        retried every minute. Connecting never switches trading on.
        """
        if self._live_error.startswith("подключение к бирже"):
            self._live_error = ""
        try:
            rpc_url = None
            if self._session is not None:
                from .live_broker import RPC_FALLBACKS, pick_rpc
                candidates = [str(getattr(self.cfg, "polygon_rpc_url", "") or "")] + list(RPC_FALLBACKS)
                rpc_url = await pick_rpc(self._session, list(dict.fromkeys(candidates)))
                if rpc_url is None:
                    raise ConnectionError("ни один узел блокчейна Polygon не ответил с сервера")
                self._live_rpc = rpc_url.split("//", 1)[-1].split("/", 1)[0]
            client = await self._live_client_factory(
                private_key=self.cfg.polymarket_private_key,
                deposit_wallet=self.cfg.polymarket_deposit_wallet,
                relayer_api_key=self.cfg.polymarket_relayer_api_key,
                relayer_address=self.cfg.polymarket_relayer_address,
                rpc_url=rpc_url,
            )
            self.paper.client = client
            # Clean slate: nothing from an earlier run may keep resting.
            await client.cancel_all()
            await self._live_check_restrictions(client)
            if not self._live_error and not await self.paper.ensure_trading_approvals():
                self._live_error = "разрешения на торговлю (approvals) не выставлены — откройте счёт на polymarket.com"
            await self._live_reconcile(initial=True)
        except Exception as exc:  # noqa: BLE001
            # Never echo exception text that could contain a credential.
            text = str(exc)
            for secret in (self.cfg.polymarket_private_key, self.cfg.polymarket_relayer_api_key):
                if secret:
                    text = text.replace(secret, "***")
            self._live_error = f"подключение к бирже: {type(exc).__name__}: {text}"[:240]
            self.paused = True
            self.paper.client = None
            self._live_attempts = getattr(self, "_live_attempts", 0) + 1
            if self._live_attempts == 1 or self._live_attempts % 30 == 0:
                self._note("ERROR", "Реальный счёт не подключён — " + self._live_error
                           + ". Повтор подключения каждую минуту.", notify=True)
            if self.running:
                self._tasks.append(asyncio.create_task(self._live_retry_later(), name="live-retry"))
            return
        if getattr(self, "_live_attempts", 0):
            self._live_attempts = 0
            self._note("INFO", "Реальный счёт: подключение восстановлено.", notify=True)
        self._tasks.append(asyncio.create_task(self.paper.run(), name="live-broker"))
        self._tasks.append(asyncio.create_task(self._live_reconcile_loop(), name="live-reconcile"))
        try:
            self.live_was_on = self.ledger.get_flag("live_armed")
        except Exception:  # noqa: BLE001
            self.live_was_on = False
        self._note("INFO", f"Реальный счёт подключён. На бирже ${usdc(self._live_balance or _ZERO):.2f}. "
                           "Реальная торговля выключена — включается только вами."
                           + (" До перезапуска реальная торговля была ВКЛЮЧЕНА." if self.live_was_on else ""),
                   notify=True)

    async def _live_check_restrictions(self, client: Any) -> None:
        """Read-only: can this account open positions, and where does Polymarket see the server."""
        try:
            closed_only = bool(await client.get_closed_only_mode())
        except Exception as exc:  # noqa: BLE001
            closed_only = None
            self._note_once("live-closed-only", "WARNING", f"Не удалось проверить режим аккаунта: {exc}", 300)
        self._live_restrictions = {"closed_only": closed_only, "server_country": "", "server_blocked": None}
        if closed_only:
            self._live_error = ("аккаунт в режиме «только закрытие позиций»: Polymarket не разрешает "
                                "открывать новые сделки")
        if self._session is not None:
            try:
                async with self._session.get("https://polymarket.com/api/geoblock") as response:
                    data = await response.json(content_type=None)
                # Informational: the server's location (the IP field is not kept).
                self._live_restrictions["server_country"] = str(data.get("country") or "")
                self._live_restrictions["server_blocked"] = bool(data.get("blocked"))
            except Exception as exc:  # noqa: BLE001
                self._note_once("live-geoblock", "WARNING", f"Не удалось проверить страну сервера: {exc}", 300)

    LIVE_MIN_CAPITAL = D("25")    # below this the exchange minimum (5 shares) leaves no room for a ladder
    LIVE_MIN_WINDOW = 10.0

    def _live_base(self) -> Decimal:
        """Money the real account works with, at cost (cash + orders + open positions)."""
        return usdc(self.portfolio.initial_cash + self.portfolio.realized)

    def _maker_fresh_start(self, reset_id: str) -> None:
        """One fresh start per MAKER_RESET_ID: full backup, then empty paper history.

        The backup file stays next to the database, so the old history can be
        brought back. The same id never resets twice (redeploys are safe).
        """
        try:
            self.ledger.acquire_process_lock()
            reset = self.ledger.backup_and_reset_paper_history("maker:" + reset_id)
            if reset.get("reset"):
                self.ledger.vacuum()
                log.info("MAKER fresh start: backup=%s cleared=%s", reset["backup_path"], reset["counts"])
                # The event feed does not exist yet here: start() shows this note.
                self._fresh_note = (f"Новый тест: история и баланс начаты заново (${self.cfg.bankroll_usd:g}). "
                                    f"Старая история сохранена: {os.path.basename(reset['backup_path'])}")
        except Exception as exc:  # noqa: BLE001
            self._reset_error = f"{type(exc).__name__}: {exc}"
            log.error("MAKER fresh start not applied (history kept): %s", self._reset_error)
        finally:
            self.ledger.release_process_lock()

    def _limits_auto(self) -> bool:
        return self.mode == "live" or (self.cfg.strategy == "maker_ladder"
                                       and bool(getattr(self.cfg, "maker_auto_limits", False)))

    def _live_resize(self) -> None:
        """Limits follow the account's capital (exchange balance for the real
        account): fixed shares, with floors so the exchange minimum order
        still fits. Paper maker accounts use the same rule, so a paper test
        trades like a real account of the same size."""
        if not self._limits_auto():
            return
        cfg = self.cfg
        if self.mode != "live":
            cfg.rung_shares = float(cfg.live_rung_shares)
        base = float(self._live_base())
        cap = float(cfg.live_capital_usd or 0) if self.mode == "live" else 0.0
        if cap > 0:
            base = min(base, cap)   # the owner's ceiling for real money
        window = min(max(base * cfg.live_window_pct / 100, self.LIVE_MIN_WINDOW), base * 0.25)
        total = min(max(base * cfg.live_total_pct / 100, 3 * window), base * 0.80)
        clip = min(max(window * cfg.live_clip_ratio, 3.0), window)
        cfg.bankroll_usd = round(base, 2)
        cfg.max_window_risk_usd = round(max(window, 0.0), 2)
        cfg.max_total_exposure_usd = round(max(total, 0.0), 2)
        cfg.order_clip_usd = round(max(clip, 0.0), 2)
        cfg.max_daily_loss_usd = round(base * cfg.live_daily_loss_pct / 100, 2)

    def _live_chain_pending(self) -> bool:
        """A merge or payout is on its way on chain but not booked yet."""
        for window in self.windows.values():
            if window.live_merge_task is not None and not window.live_merge_task.done():
                return True
            if window.live_merge_done is not None:
                return True
            if window.live_redeem_task is not None and (not window.live_redeem_task.done()
                                                        or (window.live_redeemed and not window.resolved)):
                return True
        return False

    def _live_quiet(self) -> bool:
        return (not self.paper.orders and not self.paper.ghosts
                and self.portfolio.reserved == 0 and not self._live_chain_pending())

    def _live_book_flow(self, amount: Decimal) -> Decimal:
        """A deposit (+) or withdrawal (−) on the exchange: capital, not profit."""
        amount = usdc(amount)
        if abs(amount) < D("0.01"):
            return _ZERO
        with self.portfolio.source("live:balance"):
            self.portfolio.adjust_capital(amount, allow_zero=True)
        self._persist()
        word = "Пополнение учтено" if amount > 0 else "Вывод учтён"
        self._note("INFO", f"{word}: {'+' if amount > 0 else '−'}${abs(amount)}. "
                           f"Деньги бота теперь ${self._live_base()} (это не прибыль и не убыток).", notify=True)
        return amount

    def _live_sync_capital(self, balance: Decimal) -> None:
        """Make the bot's money equal the exchange balance (or the LIVE_CAPITAL_USD ceiling)."""
        book = self.portfolio.cash + self.portfolio.reserved
        positions = self._live_base() - book
        target = balance
        cap = D(str(self.cfg.live_capital_usd or 0))
        if cap > 0:
            target = min(balance, max(cap - positions, _ZERO))
        try:
            self._live_book_flow(target - book)
        except ValueError as exc:
            self._note("ERROR", f"Не удалось учесть баланс биржи: {exc}", notify=True)
        self._live_offset = balance - (self.portfolio.cash + self.portfolio.reserved)

    def _live_update_funding(self) -> None:
        base = self._live_base()
        self._live_unfunded = base < self.LIVE_MIN_CAPITAL
        if self._live_unfunded:
            self._live_error = (f"на бирже ${usdc(self._live_balance or _ZERO):.2f}, а для торговли нужно хотя бы "
                                f"${self.LIVE_MIN_CAPITAL} — пополните счёт")
            if not self.paused:
                self.pause()
        elif self._live_error.startswith("на бирже $"):
            self._live_error = ""

    async def _live_reconcile(self, *, initial: bool = False) -> None:
        """The bot's money must move exactly like the exchange collateral.

        While stopped and idle the bot simply takes the exchange balance
        (deposits and withdrawals are booked as capital). While trading,
        money that arrives and stays is a deposit; money that disappears
        is a mismatch and stops trading.
        """
        balance = await self.paper.collateral_balance()
        self._live_balance = balance
        self._live_checked_at = time.time()
        if initial or self._live_offset is None or (
                self.paused and not self._live_drift_stop and self._live_quiet()):
            self._live_sync_capital(balance)
            self._live_resize()
            self._live_update_funding()
            self._live_mismatch = 0
            self._live_deposit_seen = 0
            return
        book = self.portfolio.cash + self.portfolio.reserved
        drift = (balance - book) - self._live_offset
        tolerance = max(D("0.50"), self._live_base() * D("0.01"))
        recent_fill = time.time() - float(getattr(self.paper, "last_fill_at", 0.0) or 0.0) < 90
        if drift > tolerance and not self._live_chain_pending():
            # A deposit: the same surplus three checks in a row (90 s) with no
            # fresh fills. A fill that is matched but not yet settled on chain
            # also shows as a surplus for a while; it changes or disappears.
            self._live_mismatch = 0
            same = self._live_deposit_amount is not None and abs(drift - self._live_deposit_amount) <= D("0.05")
            self._live_deposit_seen = self._live_deposit_seen + 1 if same and not recent_fill else (0 if recent_fill else 1)
            self._live_deposit_amount = drift
            if self._live_deposit_seen >= 3:
                cap = D(str(self.cfg.live_capital_usd or 0))
                flow = drift if cap <= 0 else min(drift, max(cap - self._live_base(), _ZERO))
                self._live_book_flow(flow)
                self._live_offset = balance - (self.portfolio.cash + self.portfolio.reserved)
                self._live_resize()
                self._live_update_funding()
                self._live_deposit_seen = 0
                self._live_deposit_amount = None
            return
        self._live_deposit_seen = 0
        self._live_deposit_amount = None
        if drift < -tolerance:
            self._live_mismatch += 1
        else:
            self._live_mismatch = 0
        if self._live_mismatch >= 3 and not self.paused:
            self._live_drift_stop = True
            gap = abs(drift).quantize(D("0.01"))
            self._live_error = (f"баланс на бирже расходится с учётом: на бирже на ${gap} "
                                f"{'меньше' if drift < 0 else 'больше'}, чем в учёте")
            unknown = getattr(self.paper, "unknown_filled", None)
            if unknown:
                self._live_error += " (на бирже исполнилась заявка без записи в учёте: " + unknown[-1] + ")"
            self.pause()
            self._note("ERROR", "Реальный счёт остановлен: " + self._live_error, notify=True)

    async def live_accept_balance(self) -> None:
        """Owner checked a mismatch stop: take the exchange balance as the truth."""
        self._live_drift_stop = False
        if self._live_error.startswith("баланс на бирже расходится"):
            self._live_error = ""
        await self._live_reconcile(initial=True)

    async def _live_reconcile_loop(self) -> None:
        while self.running:
            await asyncio.sleep(30)
            try:
                await self._live_reconcile()
            except Exception as exc:  # noqa: BLE001
                from .live_broker import LiveBroker

                text = f"{type(exc).__name__}: {exc}"
                if any(word in text for word in LiveBroker.TRANSIENT):
                    text = "кратковременный обрыв связи с биржей, повтор через 30 с"
                self._note_once("live-reconcile", "WARNING", f"Сверка с биржей: {text}", 120)

    def live_view(self) -> dict[str, Any]:
        status = self.paper.status() if self.mode == "live" else {}
        return {
            "mode": self.mode,
            "connected": getattr(self.paper, "client", None) is not None,
            "trading": self.mode == "live" and not self.paused and not self.halt_reason,
            "error": self._live_error,
            "balance": None if self._live_balance is None else str(self._live_balance),
            "balance_checked_at": self._live_checked_at or None,
            "capital": self.cfg.bankroll_usd,
            "window_cap": self.cfg.max_window_risk_usd,
            "total_cap": self.cfg.max_total_exposure_usd,
            "daily_stop": self.cfg.max_daily_loss_usd,
            "rpc": self._live_rpc,
            "restrictions": dict(self._live_restrictions),
            "unfunded": self._live_unfunded,
            "drift_stop": self._live_drift_stop,
            "base": str(self._live_base()) if self.mode == "live" else None,
            "cap": self.cfg.live_capital_usd,
            "min_capital": str(self.LIVE_MIN_CAPITAL),
            "window_pct": self.cfg.live_window_pct,
            "total_pct": self.cfg.live_total_pct,
            "daily_pct": self.cfg.live_daily_loss_pct,
            "clip": self.cfg.order_clip_usd,
            "was_on": self.live_was_on,
            "broker": status,
        }

    GHOST_DELIVERY_S = 3.0

    def _release_quiet_ghosts(self, window: Window) -> int:
        """Paper only: free a cancelled bid at once when the real-time trade
        stream shows no match that could have filled it.

        The public tape lags 5–60 s, and until it catches up every cancelled
        bid kept its cash and its place in the market budget. With a $10
        budget a few re-quotes blocked the market for most of its life. The
        stream sees every match within about a second; a bid with no sale at
        or below its price (and no buy of the other outcome at about 1 − its
        price) from placement until a few seconds after the cancel cannot
        have filled. Any gap in the stream keeps the old, slow rule.
        """
        if self.stream is None or not isinstance(self.paper, PaperBroker):
            return 0
        tokens = window.tokens
        if len(tokens) != 2:
            return 0
        other_of = {tokens["Up"]: tokens["Down"], tokens["Down"]: tokens["Up"]} if {"Up", "Down"} <= set(tokens) else {}
        if not other_of:
            return 0
        now = time.time()
        lat = max(0.0, float(getattr(self.paper, "latency_s", 0.0)))
        released = 0
        for order in self._ghosts_for(window):
            if order.cancel_ts is None or now < order.cancel_ts + lat + self.GHOST_DELIVERY_S:
                continue
            other = other_of.get(order.token_id)
            if other is None:
                continue
            since = (order.placed_at or order.cancel_ts) - 1.0
            if self.stream.no_fill_possible(order.token_id, other, order.price, since, now):
                if self.paper.release_ghost(order.order_id):
                    released += 1
        self.ghosts_released_fast = getattr(self, "ghosts_released_fast", 0) + released
        return released

    @staticmethod
    def _vol_bps(fq) -> float | None:
        """BTC volatility of the last 10 minutes, basis points per second."""
        if fq is None or not fq.spot or fq.spot <= 0:
            return None
        return float(fq.sigma_1s) / float(fq.spot) * 1e4

    def _against_trend(self, fq, now: float | None = None) -> set[str]:
        """Sides BTC is moving against: no bid on them for now.

        The move over the last ``maker_trend_s`` seconds in units of the
        10-minute one-second sigma scaled to that period (a z-score). Above
        ``maker_trend_z`` down, Up gets no bid; above it up, Down gets none.
        """
        period = float(getattr(self.cfg, "maker_trend_s", 0.0) or 0.0)
        limit = float(getattr(self.cfg, "maker_trend_z", 0.0) or 0.0)
        if period <= 0 or limit <= 0 or fq is None or self.spot is None or not fq.sigma_1s:
            return set()
        sec = int(time.time() if now is None else now)
        prices = getattr(self.spot, "prices", None)
        if prices is None:
            return set()
        last, first = prices.at(sec), prices.at(sec - int(period))
        if last is None or first is None:
            return set()
        z = (float(last) - float(first)) / (float(fq.sigma_1s) * math.sqrt(period))
        if z <= -limit:
            return {"Up"}
        if z >= limit:
            return {"Down"}
        return set()

    def _momo(self) -> bool:
        """mo-money style: bid only the model's favourite."""
        return (self.cfg.strategy == "maker_ladder" and getattr(self.cfg, "maker_fair", True)
                and getattr(self.cfg, "maker_style", "classic") == "momo")

    def _fav_floor(self) -> Decimal:
        return D(str(getattr(self.cfg, "maker_fav_min", 0.65))) if self._momo() else _ZERO

    def _min_edge(self) -> Decimal:
        """Classic: bid this far below the model. Favourite style: up to the
        model price + maker_fav_over (a negative edge)."""
        if self._momo():
            return -D(str(getattr(self.cfg, "maker_fav_over", 0.03)))
        return D(str(getattr(self.cfg, "maker_min_edge", 0.03)))

    def _late_cheap_floor(self, window: Window) -> Decimal:
        """Near the end of a window: the lowest model probability a side may be bid at."""
        last_s = float(getattr(self.cfg, "maker_late_cheap_s", 0.0) or 0.0)
        if last_s > 0 and window.seconds_to_end <= last_s:
            return D(str(getattr(self.cfg, "maker_late_cheap_p", 0.0) or 0.0))
        return _ZERO

    def _ghost_shares(self, window: Window) -> dict[str, Decimal]:
        """Shares per side in this window's cancelled bids that may still fill."""
        out: dict[str, Decimal] = {}
        for order in self._ghosts_for(window):
            out[order.outcome] = out.get(order.outcome, _ZERO) + max(order.remaining, _ZERO)
        return out

    def _ghosts_for(self, window: Window) -> list[Resting]:
        tokens = set(window.tokens.values())
        return [order for order in self.paper.ghosts.values() if order.token_id in tokens]

    def _risk_budget(self, window: Window) -> dict[str, Decimal]:
        """Cash still at risk.

        Live rungs of this window are excluded: a re-quote cancels them first.
        A ghost lock is still cash we might spend, so it counts in the account
        cap. It does not count against this window's own budget: the order is
        already cancelled and must not shrink the ladder that replaces it.
        """
        book = self.portfolio.markets.get(window.slug)
        locked_here = sum(
            (self.portfolio.locks.get(order_id, _ZERO) for order_id in window.orders.values()),
            _ZERO,
        )
        ghost_here = sum(
            (self.portfolio.locks.get(order.order_id, _ZERO) for order in self._ghosts_for(window)),
            _ZERO,
        )
        return {
            "window_spent": book.cost_basis() if book else _ZERO,
            "free_cash": self.portfolio.cash + locked_here,
            "total_exposure": self.portfolio.exposure_cost() + self.portfolio.reserved - locked_here,
            "ghost_here": ghost_here,
        }

    async def _resolve(self, window: Window) -> None:
        if window.resolved or self._session is None or self._ghosts_for(window):
            return
        winner = await self._official_winner(window)
        if winner is None:
            return
        self._cancel_window(window)
        if self.cfg.strategy != "copy_wallet":
            # The copier mirrors the wallet's own MERGE events 1:1. Merging
            # pairs on its own would diverge from the wallet's cash flow.
            await self._merge(window)
        book = self.portfolio.markets.get(window.slug)
        if book is None or book.open_shares() <= 0:
            window.resolved = True
            self.portfolio.close_if_finished(window.slug, ended=True)
            if book is not None:
                redeemed_payout = sum(
                    (D(size) * D(price) for size, price in
                     self.ledger.copied_redemptions(self.mode, window.slug)),
                    _ZERO,
                )
                # Replace a provisional MERGE row with the verified market winner.
                self.ledger.record_resolution(
                    mode=self.mode, slug=window.slug, condition_id=window.condition_id,
                    asset=window.asset, timeframe=window.timeframe, winner=winner,
                    pnl=book.realized, payout=str(usdc(redeemed_payout)), overwrite=True,
                )
                window.reported = True
                if self.cfg.strategy == "maker_ladder":
                    # Every pair was exchanged for $1 before the result: the
                    # market is still a result the owner should see.
                    self._note("INFO", self._window_closed_text(winner, book.realized), notify=True)
                    self._persist()
            return
        gas = self._gas()
        winning = book.outcomes.get(winner)
        # $1 per remaining winning share. Losers pay nothing. This is the cash
        # that comes back, not the profit: profit is that cash minus the cost.
        payout = usdc(winning.shares) if winning is not None else _ZERO
        if self.mode == "live" and not window.live_redeemed:
            # Collect the payout on chain first; book it on a later pass.
            if window.live_redeem_task is None or window.live_redeem_task.done():
                window.live_redeem_task = asyncio.get_running_loop().create_task(self._live_redeem(window))
            return
        try:
            self.portfolio.redeem(window.slug, winner, gas=gas)
        except ValueError as exc:
            self._note("ERROR", f"REDEEM учёт {window.slug}: {exc}")
            return
        window.resolved = True
        total = book.realized
        if total < 0:
            self.consecutive_losses += 1
        else:
            self.consecutive_losses = 0
        self.ledger.record_resolution(
            mode=self.mode, slug=window.slug, condition_id=window.condition_id,
            asset=window.asset, timeframe=window.timeframe, winner=winner,
            pnl=total, payout=str(payout), overwrite=True,
        )
        window.reported = True
        self._note("INFO", self._window_closed_text(winner, total), notify=True)
        self._persist()

    def _window_closed_text(self, winner: str, total: Decimal) -> str:
        """Plain words for the owner: what this 5 minutes earned and where the account stands."""
        word = "Вверх" if winner == "Up" else "Вниз"
        cents = Decimal("0.01")
        won = total.quantize(cents)
        mark = "✅" if won > 0 else ("🔻" if won < 0 else "➖")
        result = f"+${won}" if won > 0 else (f"−${-won}" if won < 0 else "$0")
        # The same number as «На счёте» on the main screen: open bets of other
        # markets count at their current price (≈ while any are open).
        balance = self.portfolio.equity(self.marks).quantize(cents)
        approx = "≈" if any(not book.closed for book in self.portfolio.markets.values()) else ""
        return f"{mark} Рынок закрыт · победил «{word}» · {result} · на счёте {approx}${balance}"

    def _report_if_closed(self, window: Window) -> None:
        book = self.portfolio.markets.get(window.slug)
        if book is None or not book.closed or window.reported:
            return
        if book.resolved:
            return
        # A flat book in the middle of the window is not a result yet.
        if window.seconds_to_end > 0:
            return
        window.reported = True
        if book.realized < 0:
            self.consecutive_losses += 1
        else:
            self.consecutive_losses = 0
        self.ledger.record_resolution(
            mode=self.mode, slug=window.slug, condition_id=window.condition_id,
            asset=window.asset, timeframe=window.timeframe, winner="MERGE",
            pnl=book.realized, payout="0",
        )

    async def _official_winner(self, window: Window) -> str | None:
        """Winner only after Gamma or the CLOB has officially closed the market.

        data-api /v2/resolutions can say status=resolved while Gamma is still
        open and the book is still priced in the middle. That row is ignored.

        When only one token is known (a window rebuilt from the ledger, or a
        market whose metadata never arrived) the official outcome names are
        still trustworthy: the market is closed and UMA resolved it, so the
        winner is accepted by name instead of being rejected for not being in
        a one-element set. That is what keeps a remaining position settleable.
        """
        known: set[str] | None = set(window.tokens) if len(window.tokens) >= 2 else None
        clob = winner_from_clob_market(
            await self._get_json(f"https://clob.polymarket.com/markets/{window.condition_id}"),
            known,
        )
        gamma_payload = await self._get_json(
            "https://gamma-api.polymarket.com/events",
            params={"slug": window.slug},
        )
        gamma = winner_from_gamma_market(_gamma_market(gamma_payload), known)
        market_payload = None
        if gamma is None:
            # Crypto up/down slugs are sometimes exposed as Gamma markets,
            # not events. Request historical/closed markets explicitly.
            market_payload = await self._get_json(
                "https://gamma-api.polymarket.com/markets",
                params={"slug": window.slug, "closed": "true"},
            )
            gamma = winner_from_gamma_market(_gamma_market(market_payload), known)
        if clob is None and gamma is None:
            observed = _gamma_market(
                market_payload if market_payload is not None else gamma_payload
            )
            if observed:
                self._note_once(
                    f"resolution-pending:{window.slug}",
                    "WARNING",
                    f"Итог {window.slug} пока не подтверждён: "
                    f"closed={observed.get('closed')} "
                    f"UMA={observed.get('umaResolutionStatus')} "
                    f"V2={observed.get('resolutionStatus')} "
                    f"prices={str(observed.get('outcomePrices') or '—')[:80]}",
                    300,
                )
            else:
                self._note_once(
                    f"resolution-missing:{window.slug}",
                    "WARNING",
                    f"API не вернул данные официального итога {window.slug}; позиция сохранена",
                    300,
                )
        if clob and gamma and clob != gamma:
            if window.slug not in self._resolution_conflict:
                self._resolution_conflict.add(window.slug)
                self._note("ERROR", f"Резолюция {window.slug}: CLOB {clob}, Gamma {gamma}. Ждём совпадения.")
            return None
        return clob or gamma

    async def _official_payouts(self, window: Window) -> dict[str, Decimal] | None:
        """Return verified per-outcome payouts for a closed, officially resolved market."""
        known: set[str] | None = set(window.tokens) if len(window.tokens) >= 2 else None
        clob_payload = await self._get_json(
            f"https://clob.polymarket.com/markets/{window.condition_id}"
        )
        clob_payouts = payouts_from_clob_market(clob_payload, known)

        gamma_payload = await self._get_json(
            "https://gamma-api.polymarket.com/events",
            params={"slug": window.slug},
        )
        gamma_payouts = payouts_from_gamma_market(_gamma_market(gamma_payload), known)
        if not gamma_payouts:
            # Data API position slugs can be market slugs rather than event slugs.
            market_payload = await self._get_json(
                "https://gamma-api.polymarket.com/markets",
                params={"slug": window.slug, "closed": "true"},
            )
            gamma_payouts = payouts_from_gamma_market(_gamma_market(market_payload), known)

        if clob_payouts and gamma_payouts:
            outcomes = set(clob_payouts) | set(gamma_payouts)
            if any(
                abs(clob_payouts.get(name, _ZERO) - gamma_payouts.get(name, _ZERO)) > D("0.000001")
                for name in outcomes
            ):
                if window.slug not in self._resolution_conflict:
                    self._resolution_conflict.add(window.slug)
                    self._note("ERROR", f"Резолюция {window.slug}: CLOB и Gamma расходятся по выплатам. Ждём совпадения.")
                return None
            return gamma_payouts
        return clob_payouts or gamma_payouts

    async def _get_json(self, url: str, params: dict | None = None) -> Any:
        if self._session is None:
            return None
        try:
            async with self._session.get(url, params=params) as response:
                if response.status != 200:
                    return None
                return await response.json(content_type=None)
        except Exception as exc:  # noqa: BLE001
            self._note("ERROR", f"Резолюция: {exc}")
            return None

    def _gas(self) -> Decimal:
        # PAPER settlement has no on-chain transaction and therefore no gas.
        return _ZERO

    async def _housekeep_loop(self) -> None:
        while self.running:
            try:
                self._housekeep_once()
            except Exception as exc:  # noqa: BLE001
                # A bookkeeping error must not cancel this task. Quoting
                # lives in _trade_loop and keeps running either way.
                self._note("ERROR", f"Фон: {exc}. Котировки продолжаются.")
            await asyncio.sleep(15)

    def _housekeep_once(self) -> None:
        if self.cfg.strategy == "copy_wallet" and self.cfg.copy_import_positions and not self._copy_positions_ready:
            return
        now = time.time()
        if now - self._last_equity_ts > 30:
            # Limits follow the account's current money (start + booked
            # profit), paper and real alike: a win raises them, a loss lowers.
            self._live_resize()
            try:
                # An entry-price fallback is not a market valuation. Do not
                # write it into the equity history or it will corrupt future
                # daily/weekly baselines and performance charts.
                if self._valuation_complete():
                    equity = self.portfolio.equity(self.marks)
                    self.ledger.record_equity(
                        mode=self.mode, equity=str(equity), cash=str(self.portfolio.cash),
                        realized=str(self.portfolio.realized),
                    )
                self._last_equity_ts = now
                self._persist(copy=False)
                if now - self._last_accounting_check >= 60:
                    self._last_accounting_check = now
                    self.verify_accounting()
                if self._copy_dirty:
                    self._persist_copy(force=True)
            except Exception as exc:  # noqa: BLE001
                self._note("ERROR", f"Запись капитала: {exc}. Котировки продолжаются.")
        stale = []
        for slug, window in self.windows.items():
            book = self.portfolio.markets.get(slug)
            still_open = book is not None and not book.closed
            if still_open:
                if window.end_ts > 0 and window.end_ts < now - 6 * 3600 and slug not in self._stuck_noted:
                    self._stuck_noted.add(slug)
                    if self.cfg.strategy == "copy_wallet":
                        self._note(
                            "WARNING",
                            f"Позиция {slug} остаётся в PAPER-учёте более 6 часов: "
                            "автопогашение отключено, ожидается REDEEM целевого кошелька",
                        )
                    else:
                        self._note("ERROR", f"Окно {slug} без итога больше 6 часов, позиция сохранена")
                continue
            if window.end_ts > 0 and window.end_ts < now - 600:
                stale.append(slug)
            elif window.end_ts <= 0 and window.marks_at < now - 3600:
                # Unknown close time and untouched for an hour: drop the view.
                stale.append(slug)
        for slug in stale:
            self.windows.pop(slug, None)
            for key in [key for key in self.marks if key[0] == slug]:
                self.marks.pop(key, None)
                self.mark_updated_at.pop(key, None)
        # Bound everything that otherwise grows for the life of the process.
        self.copy.prune()
        if len(self._meta_retry_at) > 2000:
            self._meta_retry_at = dict(list(self._meta_retry_at.items())[-1000:])
        if len(self._note_last) > 500:
            self._note_last = dict(list(self._note_last.items())[-250:])
        if len(self._stale_tape) > 1000:
            self._stale_tape.clear()
        if len(self._stuck_noted) > 1000:
            self._stuck_noted.clear()
        if len(self._resolution_conflict) > 1000:
            self._resolution_conflict.clear()
        dropped = self.portfolio.prune_closed(max_age_s=3 * 86400)
        if dropped:
            self._persist(copy=False)

    # ---- health and statistics -------------------------------------------

    def health(self) -> dict[str, Any]:
        """One honest status for people: never "working" without fresh data.

        status: ok | waiting | warning | error | paused
        """
        now = time.time()
        mono = time.monotonic()
        stale_s = float(self.cfg.copy_feed_stale_s)
        uptime = now - self._started_at
        components: list[dict[str, Any]] = []

        def add(name: str, status: str, text: str) -> None:
            components.append({"name": name, "status": status, "text": text})

        copy_mode = self.cfg.strategy == "copy_wallet"
        if not self.running:
            add("data_api" if copy_mode else "bot", "error", "бот не запущен")
        elif copy_mode:
            last = self._copy_feed_last_ok.get("trades")
            if last is None:
                add("data_api", "waiting" if uptime < stale_s else "error",
                    "ждём первый ответ ленты сделок" if uptime < stale_s else "лента сделок ни разу не ответила")
            else:
                age = mono - last
                add("data_api", "ok" if age <= stale_s else "error",
                    f"лента сделок ответила {age:.0f} с назад")
            last_act = self._copy_feed_last_ok.get("activity")
            if last_act is not None:
                age = mono - last_act
                limit = max(stale_s, 3 * float(self.cfg.copy_activity_poll_s))
                add("activity", "ok" if age <= limit else "warning",
                    f"лента MERGE/REDEEM ответила {age:.0f} с назад")
        if self._last_book_ok:
            age = now - self._last_book_ok
            add("order_book", "ok", f"цены с Polymarket получены {age:.0f} с назад")
        else:
            add("order_book", "waiting", "цены с Polymarket ещё не запрашивались")
        if self._last_db_error and self._last_db_error >= self._last_db_ok:
            add("database", "error", "последнее сохранение не удалось")
        else:
            add("database", "ok", "всё сохраняется")
        check = self._accounting_check or {}
        if check:
            add("accounting", "ok" if check.get("ok") else "error",
                "деньги сходятся, каждый доллар учтён" if check.get("ok")
                else "деньги не сходятся: " + "; ".join(check.get("problems", [])[:2]))
        else:
            add("accounting", "waiting", "проверка денег ещё не выполнялась")
        if copy_mode:
            pending = [job for job in self.copy.jobs if not job.done]
            oldest = max((self._clock() - job.detected_at for job in pending), default=0.0)
            waiting = sum(len(b.members) for b in self.aggregator.buckets)
            add("queue", "warning" if oldest > 60 else "ok",
                f"в очереди {len(pending)} событий, ждут объединения {waiting}"
                + (f", старейшее {oldest:.0f} с" if pending else ""))
        # Positions in markets that already ended have no order book; they wait
        # for the official result. Only live markets without a fresh price warn.
        now_clock = self._clock()
        live_missing = settling = 0
        for slug, book in self.portfolio.markets.items():
            if book.closed:
                continue
            window = self.windows.get(slug)
            end = (window.end_ts if window is not None and window.end_ts > 0 else None) or _window_end(slug) or 0
            for outcome, lot in book.outcomes.items():
                if lot.shares <= 0:
                    continue
                updated = self.mark_updated_at.get((slug, outcome))
                fresh = updated is not None and now_clock - updated <= 30
                if end and now_clock >= end:
                    settling += 1
                elif not fresh:
                    live_missing += 1
        if live_missing:
            add("valuation", "warning", f"нет свежей цены у {live_missing} ставок в идущих рынках")
        if settling:
            add("settlement", "waiting", f"рынок закончился, ждём официальный итог: ставок {settling} (обычно до минуты)")
        if (copy_mode and self.cfg.copy_size_mode == "adaptive"
                and getattr(self, "_copy_scale_value", None) is None and self.running and uptime > 60):
            add("sizing", "warning", "коэффициент размера ещё не рассчитан (ждём баланс кошелька)")
        try:
            import shutil

            usage = shutil.disk_usage(os.path.dirname(os.path.abspath(self.cfg.db_path)) or ".")
            used_pct = 100.0 * usage.used / usage.total if usage.total else 0.0
            free_mb = usage.free / 1e6
            add("disk", "error" if used_pct >= 95 else ("warning" if used_pct >= 80 else "ok"),
                f"занято {used_pct:.0f}%, свободно " + f"{free_mb:,.0f}".replace(",", " ") + " МБ")
        except OSError:
            pass
        recent_errors = sum(1 for ts in self._error_times if now - ts <= 900)
        # One transient API hiccup (e.g. a Polymarket HTTP 500 that the next
        # poll recovers from) is not a warning; repeated errors are.
        add("errors", "warning" if recent_errors >= 3 else "ok",
            ("за последние 15 минут нет" if not recent_errors else f"за последние 15 минут: {recent_errors}")
            + (" (единичный сбой связи, повтор прошёл)" if 0 < recent_errors < 3 else ""))

        if not copy_mode and self.running:
            live = [w for w in self.windows.values()
                    if not w.resolved and in_entry_window(w.seconds_from_start, w.seconds_to_end)]
            resting = len(self.paper.orders)
            if self._last_book_ok:
                book_age = now - self._last_book_ok
                if live and book_age > 60:
                    components = [c for c in components if c["name"] != "order_book"]
                    add("order_book", "error", f"цены с Polymarket не обновлялись {book_age:.0f} с")
            if self._last_tape_ok:
                add("tape", "ok", f"сделки на рынке получены {now - self._last_tape_ok:.0f} с назад")
            if self.stream is not None:
                st = self.stream.status()
                if self.stream.healthy():
                    add("stream", "ok", f"цены приходят мгновенно (рынков: {(st['books'] + 1) // 2}), "
                        f"заявки пересчитываются каждые {self._loop_interval():g} с")
                else:
                    add("stream", "warning" if live else "waiting",
                        "быстрое подключение пропало — цены берутся раз в 2 с, бот работает"
                        + (f" ({st['last_error']})" if st["last_error"] else ""))
            if self.spot is not None:
                sp = self.spot.status()
                if self.spot.healthy(now):
                    add("spot", "ok", f"${sp['price']:,.0f}, обновлена {sp['lag_ms'] or 0:.0f} мс назад ({sp['source']})")
                else:
                    add("spot", "warning" if live else "waiting",
                        "нет свежей цены BTC — новые ставки не делаются"
                        + (f" ({sp['last_error']})" if sp["last_error"] else ""))
            if self.mode == "live":
                bs = self.paper.status()
                if self._live_unfunded:
                    add("live", "waiting", "ждёт пополнения: " + self._live_error)
                elif self._live_error:
                    add("live", "error", self._live_error)
                elif getattr(self.paper, "client", None) is None:
                    add("live", "warning", "не подключён к бирже")
                elif not self.paused and (bs["heartbeat_age_s"] is None or bs["heartbeat_age_s"] > 15):
                    add("live", "error", "нет связи с биржей — биржа сама отменит заявки")
                elif not self.paused and bs["poll_age_s"] is not None and bs["poll_age_s"] > 10:
                    add("live", "warning", f"покупки не проверялись {bs['poll_age_s']:.0f} с")
                else:
                    add("live", "ok" if not self.paused else "paused",
                        f"на бирже ${usdc(self._live_balance or _ZERO):.2f}, заявок {bs['orders']}, "
                        f"биржа отклонила {bs['rejected']}" + ("" if not self.paused else " · торговля выключена"))
            run_min = max(1.0, (now - self._started_at) / 60.0)
            misses = int(getattr(self.paper, "release_misses", 0) or 0)
            fast = int(getattr(self, "ghosts_released_fast", 0) or 0)
            if fast or misses:
                add("ghost_release", "warning" if misses else "ok",
                    f"отменённые заявки освобождены сразу: {fast}"
                    + (f"; лента потом показала сделку по {misses} из них — учебный счёт мог не учесть покупку"
                       if misses else "; ни одной пропущенной сделки"))
            add("requests", "ok",
                f"поставлено {self.paper.placed_count}, отменено {self.paper.cancel_count} "
                f"(в среднем {(self.paper.placed_count + self.paper.cancel_count) / run_min:.0f} в минуту)")
            too_fast = [w.plan.get("why", "") for w in self.windows.values()
                    if not w.resolved and isinstance(w.plan, dict)
                    and str(w.plan.get("why", "")).startswith("BTC движется")]
            if too_fast:
                add("quoting", "waiting", "новых заявок нет: " + too_fast[0] + " — это защита, не ошибка")
            else:
                add("quoting", "ok" if live else "waiting",
                    f"открытых рынков {len(live)}, заявок ждут продавца {resting}")
            if self.halt_reason:
                add("risk", "warning", f"сработал стоп ({self.halt_reason}) — новые ставки только завтра")
        if self.paused:
            status = "paused"
        elif any(c["status"] == "error" for c in components):
            status = "error"
        elif any(c["status"] == "warning" for c in components):
            status = "warning"
        elif copy_mode and (not self._copy_last_seen_at or self._clock() - self._copy_last_seen_at > 900):
            status = "waiting"
        elif not copy_mode and not any(c["name"] == "quoting" and c["status"] == "ok" for c in components):
            status = "waiting"
        else:
            status = "ok"
        return {
            "status": status,
            "components": components,
            "last_event_at": self._copy_last_seen_at or None,
            "checked_at": now,
            "uptime_s": round(uptime, 1),
        }

    def maker_view(self) -> dict[str, Any]:
        """What the maker strategy is doing right now, for the status screen."""
        live = [w for w in self.windows.values()
                if not w.resolved and in_entry_window(w.seconds_from_start, w.seconds_to_end)]
        day = time.time() - 86400
        fills, _ = self.ledger.activity_feed(self.mode, kind="fill", since=day, limit=1)
        _, fills_24h = self.ledger.activity_feed(self.mode, kind="fill", since=day, limit=0)
        _, merges_24h = self.ledger.activity_feed(self.mode, kind="merge", since=day, limit=0)
        _, results_24h = self.ledger.activity_feed(self.mode, kind="result", since=day, limit=0)
        return {
            "markets_live": [w.slug for w in sorted(live, key=lambda w: w.end_ts)],
            "orders": [
                {"outcome": o.outcome, "price": str(o.price), "remaining": str(o.remaining),
                 "slug": next((w.slug for w in self.windows.values() if o.order_id in w.orders.values()), "")}
                for o in sorted(self.paper.open_orders(), key=lambda o: (o.outcome, -o.price))
            ],
            "locked": str(self.portfolio.reserved),
            "locked_resting": str(usdc(sum(
                (self.portfolio.locks.get(o.order_id, _ZERO) for o in self.paper.open_orders()), _ZERO))),
            "locked_cancelled": str(usdc(sum(
                (self.portfolio.locks.get(o.order_id, _ZERO) for o in self.paper.ghosts.values()), _ZERO))),
            "last_fill_at": fills[0]["ts"] if fills else None,
            "fills_24h": fills_24h, "merges_24h": merges_24h, "results_24h": results_24h,
            "halt_reason": self.halt_reason,
            "assets": list(self.cfg.enabled_assets),
            "timeframes": list(self.cfg.enabled_timeframes),
            "fair": {slug: round(p, 4) for slug, p in self._last_fair.items()
                     if slug in self.windows and not self.windows[slug].resolved},
            "spot": self.spot.status() if self.spot is not None else None,
            "min_edge": getattr(self.cfg, "maker_min_edge", 0.03),
        }

    def capital_view(self) -> dict[str, Any]:
        """Where the money is: free, safety reserve, available for new copies, in positions."""
        if self.cfg.strategy != "copy_wallet":
            exposure = self.portfolio.exposure_cost() + self.portfolio.reserved
            room = D(str(self.cfg.max_total_exposure_usd)) - exposure
            return {
                "maker": True,
                "cash": str(self.portfolio.cash),
                "locked_in_orders": str(self.portfolio.reserved),
                "positions_value": str(self.portfolio.mark_value(self.marks)),
                "positions_cost": str(self.portfolio.exposure_cost()),
                "positions_count": sum(
                    1 for book in self.portfolio.markets.values() if not book.closed
                    for lot in book.outcomes.values() if lot.shares > 0
                ),
                "available_for_new": str(usdc(max(_ZERO, min(self.portfolio.cash, room)))),
                "total_cap": str(self.cfg.max_total_exposure_usd),
                "window_cap": str(self.cfg.max_window_risk_usd),
            }
        equity_floor = self._conservative_sizing_equity()
        reserve = _ZERO
        if self.cfg.copy_size_mode == "adaptive":
            utilization = D(str(getattr(self.cfg, "copy_adaptive_utilization", 0.70)))
            reserve = usdc(min(self.portfolio.cash, equity_floor * (D("1") - utilization)))
        budget = self._buy_budget("")
        return {
            "cash": str(self.portfolio.cash),
            "safety_reserve": str(reserve),
            "available_for_new": str(budget.amount),
            "available_binding": budget.binding,
            "locked_in_orders": str(self.portfolio.reserved),
            "positions_value": str(self.portfolio.mark_value(self.marks)),
            "positions_count": sum(
                1 for book in self.portfolio.markets.values() if not book.closed
                for lot in book.outcomes.values() if lot.shares > 0
            ),
            "waiting_small_trades": sum(len(b.members) for b in self.aggregator.buckets),
        }

    def balance_advice(self) -> dict[str, Any]:
        """What the current balance means for copying, computed from live numbers."""
        equity = self._conservative_sizing_equity()
        value = getattr(self, "_copy_wallet_value", None)
        utilization = D(str(self.cfg.copy_adaptive_utilization))
        mins = [w.min_shares for w in self.windows.values() if w.min_shares > 0]
        min_shares = min(mins) if mins else D("5")
        scale = None
        if value:
            scale = min(D("1"), equity * utilization / value)
        tips: list[str] = []
        if scale is not None and scale > 0:
            tips.append(f"Сейчас каждая сделка кошелька уменьшается примерно до {float(scale) * 100:.1f}% (ADAPTIVE).")
            tips.append(
                f"Сделки кошелька меньше ~{float(min_shares / scale):.0f} акций по отдельности ниже минимума "
                f"биржи ({min_shares:g} акций) — бот объединяет их с похожими."
            )
            if scale >= 1:
                tips.append("Баланс не меньше доли кошелька: ADAPTIVE ограничен копией 1:1.")
        else:
            tips.append("Стоимость кошелька ещё не измерена — точный коэффициент появится после первого расчёта.")
        trade_cap = equity * D(str(self.cfg.copy_max_trade_pct)) / 100
        market_cap = equity * D(str(self.cfg.copy_max_market_pct)) / 100
        if self.cfg.copy_max_trade_pct:
            tips.append(f"Лимит на сделку {self.cfg.copy_max_trade_pct:g}% = {usdc(trade_cap)} $; на рынок "
                        f"{self.cfg.copy_max_market_pct:g}% = {usdc(market_cap)} $. Лимиты в процентах сами подстраиваются под баланс.")
        if equity < 500:
            tips.append("Рекомендация: при балансе меньше $500 большинство сделок кошелька будут ниже минимума — "
                        "увеличьте капитал или включите SCALE с коэффициентом побольше.")
        elif equity > 50000:
            tips.append("Рекомендация: при большом балансе следите за глубиной стакана — крупные копии чаще исполняются частично.")
        tips.append("Рекомендуемые настройки: ADAPTIVE, резерв 30%, лимит на сделку 5%, на рынок 15%, все позиции 70%.")
        return {
            "equity": str(equity),
            "wallet_value": str(value) if value is not None else None,
            "scale": str(scale) if scale is not None else None,
            "min_shares": str(min_shares),
            "tips": tips,
        }

    async def probe_wallet(self, address: str) -> dict[str, Any]:
        """Read-only check of a public address on the Data API before switching."""
        address = str(address or "").strip()
        if not is_valid_wallet_address(address):
            return {"valid": False, "reason": "неверный формат: нужен 0x и 40 шестнадцатеричных символов"}
        result: dict[str, Any] = {"valid": True, "address": address.lower(), "reachable": False}
        if self._session is None:
            return result
        payload = await self._wallet_api_page(
            TRADE_ENDPOINTS[0],
            {"user": address.lower(), "limit": "5", "taker_only": "false",
             "_": str(time.time_ns() // 1_000_000)},
            "Проверка кошелька",
        )
        rows = self._page_rows(payload) if payload is not None else None
        if rows is None:
            return result
        result["reachable"] = True
        own = [row for row in rows if is_target_wallet(row, address)]
        result["recent_trades"] = len(own)
        if own:
            result["last_trade_ts"] = max(self._copy_row_timestamp(row) for row in own)
            result["name"] = str(own[0].get("name") or own[0].get("pseudonym") or "")
        return result

    def statistics(self) -> dict[str, Any]:
        """Every figure from one source: the portfolio + its journal + the ledger."""
        check = self.verify_accounting()
        replay = self._replay
        today = time.strftime("%Y-%m-%d", time.gmtime())
        valuation_complete = self._valuation_complete()
        equity = self.portfolio.equity(self.marks)
        initial = self.portfolio.initial_cash
        stats = self.ledger.stats(self.mode)
        turnover = D(str(stats.get("notional") or 0))
        return {
            "turnover": str(turnover),
            "return_on_turnover_pct": (
                round(float(self.portfolio.realized / turnover * 100), 2) if turnover > 0 else None
            ),
            "initial": str(initial),
            "equity": str(equity),
            "valuation_complete": valuation_complete,
            "cash": str(self.portfolio.cash),
            "reserved": str(self.portfolio.reserved),
            "positions_value": str(self.portfolio.mark_value(self.marks)),
            "positions_cost": str(self.portfolio.exposure_cost()),
            "realized": str(self.portfolio.realized),
            "unrealized": str(self.portfolio.unrealized(self.marks)),
            "fees": str(self.portfolio.fees_paid),
            "total_pnl": str(usdc(equity - initial)),
            "return_pct": round(float((equity - initial) / initial * 100), 2) if initial > 0 else None,
            "realized_today": str(usdc(replay.realized_by_day.get(today, _ZERO))) if replay else "0",
            "fees_today": str(usdc(replay.fees_by_day.get(today, _ZERO))) if replay else "0",
            "day_pnl": str(self.portfolio.day_pnl(equity)),
            "journal_since": replay.opened_at if replay else None,
            "by_outcome": {k: str(usdc(v)) for k, v in (replay.realized_by_outcome.items() if replay else [])},
            "markets": stats.get("markets", 0),
            "wins": stats.get("wins", 0),
            "losses": stats.get("losses", 0),
            "win_rate_pct": stats.get("win_rate_pct", 0.0),
            "averages": self.ledger.resolution_averages(self.mode),
            "drawdown": self.ledger.max_drawdown(self.mode),
            "breakdown": self.ledger.breakdown(self.mode),
            "fates": self.ledger.event_fates(self.mode),
            "skip_reasons": self.ledger.skip_reasons(self.mode),
            "accounting_ok": bool(check.get("ok")),
            "accounting_problems": check.get("problems", []),
        }

    def _latency_percentile(self, metric: str, percentile: float) -> float | None:
        values = sorted(
            sample[metric] for sample in self._copy_latency_samples
            if metric in sample and math.isfinite(sample[metric])
        )
        if not values:
            return None
        index = max(0, min(len(values) - 1, math.ceil(percentile * len(values)) - 1))
        return round(values[index], 3)

    def positions_view(self) -> list[dict[str, Any]]:
        """Open lots with their mark, mark source and unrealized result."""
        positions: list[dict[str, Any]] = []
        for slug, book in self.portfolio.markets.items():
            if book.closed:
                continue
            for name, lot in book.outcomes.items():
                if lot.shares <= 0:
                    continue
                key = (slug, name)
                mark = self.marks.get(key, lot.avg_price())
                updated_at = self.mark_updated_at.get(key)
                mark_age_s = max(0.0, self._clock() - updated_at) if updated_at is not None else None
                mark_source = (
                    "best_bid" if mark_age_s is not None and mark_age_s <= 30
                    else ("cached_bid" if mark_age_s is not None else "entry_fallback")
                )
                value = usdc(lot.shares * mark)
                positions.append({
                    "slug": slug,
                    "asset": book.asset,
                    "timeframe": book.timeframe,
                    "outcome": name,
                    "shares": str(lot.shares),
                    "avg_price": str(lot.avg_price()),
                    "cost": str(lot.cost),
                    "fees": str(lot.fees),
                    "mark": str(mark),
                    "mark_source": mark_source,
                    "mark_age_s": round(mark_age_s, 1) if mark_age_s is not None else None,
                    "value": str(value),
                    "unrealized": str(usdc(value - lot.cost - lot.fees)) if mark_source == "best_bid" else None,
                    # Estimate at the last known price, always available.
                    "estimate": str(usdc(value - lot.cost - lot.fees)),
                    "ended": bool(slug in self.windows and self.windows[slug].end_ts > 0
                                  and self.windows[slug].seconds_to_end <= 0),
                })
        return positions

    def pulse(self, series_s: int = 0) -> dict[str, Any]:
        """Light, read-only live view for the app: BTC price, open markets,
        the model's view and our resting bids. Polled every second, so it
        reads memory only (no database, no bookkeeping side effects)."""
        now = time.time()
        prices = getattr(self.spot, "prices", None) if self.spot is not None else None
        spot = None
        series: list[list[float]] = []
        if prices is not None:
            spot = prices.last_price or None
            if series_s > 0:
                sec = int(now)
                for s in range(sec - min(int(series_s), 1800), sec + 1):
                    if s in prices.prices:
                        series.append([s, float(prices.prices[s])])
        windows = []
        for w in sorted(self.windows.values(), key=lambda w: w.end_ts):
            if w.end_ts <= 0 or w.end_ts < now - 90 or w.start_ts > now + 600:
                continue
            start_price = None
            if prices is not None and w.start_ts <= now:
                try:
                    start_price = window_avg(prices, int(w.start_ts))
                except Exception:  # noqa: BLE001
                    start_price = None
            orders = []
            for oid in list(getattr(w, "orders", {}).values()):
                o = self.paper.orders.get(oid) if hasattr(self.paper, "orders") else None
                if o is not None:
                    orders.append({"outcome": o.outcome, "price": float(o.price), "shares": float(o.remaining)})
            windows.append({
                "slug": w.slug, "asset": w.asset, "timeframe": w.timeframe,
                "start_ts": w.start_ts, "end_ts": w.end_ts,
                "start_price": start_price, "fair_up": self._last_fair.get(w.slug),
                "resolved": bool(getattr(w, "resolved", False)),
                "plan": dict(w.plan or {}), "orders": orders,
            })
        return {
            "now": now, "spot": spot, "series": series, "windows": windows,
            "paused": self.paused, "halt_reason": self.halt_reason, "running": self.running,
            "mode": self.mode,
            "style": "momo" if self._momo() else "classic",
            "fav_min": float(self._fav_floor()) if self._momo() else None,
            "fav_over": float(getattr(self.cfg, "maker_fav_over", 0.03)) if self._momo() else None,
        }

    def snapshot(self) -> dict[str, Any]:
        equity = self.portfolio.equity(self.marks)
        stats = {}
        try:
            stats = self.ledger.stats(self.mode)
        except Exception:  # noqa: BLE001
            stats = {}
        positions = self.positions_view()
        mark_coverage = self._mark_coverage()
        valuation_complete = self._valuation_complete()
        if valuation_complete:
            self.portfolio.roll_day(equity)
        now = time.time()
        floor = float(self.cfg.paper_stats_since_ts or 0)
        # A timestamp in the future would make every window start after "now"
        # and hide fills that just happened. Ignore that. A past floor only
        # drops history from before it; anything newer still counts.
        if floor <= 0 or floor > now:
            floor = 0.0

        def _since(window_sec: float) -> float:
            start = now - window_sec
            return max(start, floor)

        edge = {
            "d7": self.ledger.turnover(self.mode, _since(7 * 86400)),
            "d14": self.ledger.turnover(self.mode, _since(14 * 86400)),
            "d30": self.ledger.turnover(self.mode, _since(30 * 86400)),
        }
        try:
            series = self.ledger.equity_series(self.mode)
        except Exception:  # noqa: BLE001
            series = []
        cutoff_7d = time.time() - 7 * 86400
        anchor_7d = self.ledger.equity_anchor(self.mode, cutoff_7d)
        pnl_7d = (
            str(usdc(equity - D(anchor_7d["equity"])))
            if anchor_7d is not None
            else str(usdc(equity - self.portfolio.initial_cash))
        ) if valuation_complete else None
        slug_by_order: dict[str, str] = {}
        for window in self.windows.values():
            for order_id in window.orders.values():
                slug_by_order[order_id] = window.slug
        open_orders = []
        if self.mode in ("paper", "live"):
            for order in self.paper.open_orders():
                open_orders.append({
                    "outcome": order.outcome,
                    "price": str(order.price),
                    "remaining": str(order.remaining),
                    "queue_ahead": str(order.queue_ahead),
                    "placed_at": order.placed_at,
                    "slug": slug_by_order.get(order.order_id, ""),
                })
        return {
            "mode": self.mode,
            "running": self.running and not self.paused and not self.halt_reason,
            "paused": self.paused,
            "halt_reason": self.halt_reason,
            "preset": self.cfg.strategy,
            "strategy": self.cfg.strategy,
            "strategy_title": _strategy_title(self.cfg.strategy),
            "strategy_lines": _strategy_lines(self.cfg),
            "shadow_pnl": str(self.copy.shadow.cumulative(self.marks)) if self.cfg.strategy == "copy_wallet" else None,
            "shadow_basis": "since_tracking_started" if self.cfg.strategy == "copy_wallet" else None,
            "copy_scale": self._scale_label() if self.cfg.strategy == "copy_wallet" else None,
            "copy_max_slip": self.cfg.copy_max_slip if self.cfg.strategy == "copy_wallet" else None,
            "copy": (
                {
                    "target_wallet": self.cfg.copy_wallet.lower(),
                    "size_mode": self.cfg.copy_size_mode,
                    "scope": list(self.cfg.copy_slug_prefixes),
                    "poll_s": self.cfg.copy_poll_s,
                    "slip": self.cfg.copy_max_slip,
                    # Trade seeding is what actually starts the copying. The
                    # activity feed is reported separately so a slow endpoint
                    # does not make the whole copier look idle.
                    "seeded": bool(self.copy.seeded),
                    "activity_seeded": bool(self.copy.seeded_activity),
                    "seen": len(self.copy.seen_tx),
                    "applied": len(self.copy.applied),
                    "pending": sum(1 for job in self.copy.jobs if not job.done),
                    "counters": dict(self.copy.counters),
                    "last_lag_s": round(self._copy_last_lag, 3),
                    "last_detection_lag_s": round(self._copy_detection_lag, 3),
                    "last_execution_lag_s": round(self._copy_execution_lag, 3),
                    "last_event_at": self._copy_last_seen_at,
                    "latency_percentiles": {
                        name: {
                            "p50": self._latency_percentile(name, 0.50),
                            "p95": self._latency_percentile(name, 0.95),
                        }
                        for name in ("detection", "decision", "execution", "total", "commit_ms")
                    },
                    "exec_latency_ms": int(getattr(self.cfg, "copy_exec_latency_ms", 0)),
                    "window_cap_usd": self.cfg.copy_window_cap_usd,
                    "exposure_cap_usd": self.cfg.copy_exposure_cap_usd,
                }
                if self.cfg.strategy == "copy_wallet"
                else None
            ),
            "copies": self.ledger.copies(self.mode, limit=40) if self.cfg.strategy == "copy_wallet" else [],
            "equity": str(equity) if valuation_complete else None,
            "valuation_complete": valuation_complete,
            "cash": str(self.portfolio.cash),
            "reserved": str(self.portfolio.reserved),
            "initial": str(self.portfolio.initial_cash),
            "realized": str(self.portfolio.realized),
            "unrealized": str(self.portfolio.unrealized(self.marks)) if valuation_complete else None,
            "day_pnl": str(self.portfolio.day_pnl(equity)) if valuation_complete else None,
            "pnl_7d": pnl_7d,
            "pnl_all": str(usdc(equity - self.portfolio.initial_cash)) if valuation_complete else None,
            "fees_paid": str(self.portfolio.fees_paid),
            "gas_paid": str(self.portfolio.gas_paid),
            "maker_rebates": str(self.portfolio.maker_rebates),
            "taker_rebates": str(self.portfolio.taker_rebates),
            "liquidity_rewards": str(self.portfolio.liquidity_rewards),
            "edge": edge,
            # Never display hard-coded target-wallet returns. Historical wallet
            # PnL is not derivable from the current public trade tape alone.
            "wallet_edge": [],
            "exposure": str(self.portfolio.exposure_cost()),
            "consecutive_losses": self.consecutive_losses,
            "stats": stats,
            "breakdown": self.ledger.breakdown(self.mode) if self.ledger else [],
            "positions": positions,
            "mark_coverage": mark_coverage,
            "orders": open_orders,
            "windows": [
                {
                    "slug": w.slug, "asset": w.asset, "timeframe": w.timeframe,
                    # Infinity is not valid JSON for the browser. Unknown
                    # close time is reported as null.
                    "seconds_to_end": round(w.seconds_to_end, 1) if w.end_ts > 0 else None,
                    "quoting": (
                        self.cfg.strategy != "copy_wallet"
                        and in_entry_window(w.seconds_from_start, w.seconds_to_end)
                        and not self.paused and not self.halt_reason
                    ),
                    "copying": self.cfg.strategy == "copy_wallet" and not w.resolved,
                    "plan": w.plan,
                }
                for w in sorted(self.windows.values(), key=lambda w: w.end_ts)
                if not w.resolved
            ],
            "fills": self.ledger.recent_fills(self.mode),
            "merges": self.ledger.recent_merges(self.mode),
            "resolutions": self.ledger.recent_resolutions(self.mode),
            "equity_series": series,
            "events": self.events[-30:],
            "errors": self.errors[-20:],
            "fee_regime": fee_regime_label(),
            "limits": {
                "order_clip_usd": self.cfg.order_clip_usd,
                "max_window_risk_usd": self.cfg.max_window_risk_usd,
                "max_total_exposure_usd": self.cfg.max_total_exposure_usd,
                "max_daily_loss_usd": self.cfg.max_daily_loss_usd,
                "max_consecutive_losses": self.cfg.max_consecutive_losses,
                "copy_window_cap_usd": self.cfg.copy_window_cap_usd,
                "copy_exposure_cap_usd": self.cfg.copy_exposure_cap_usd,
                "copy_risk_limits": self.cfg.copy_use_risk_limits,
            },
            "assets": self.cfg.enabled_assets,
            "timeframes": self.cfg.enabled_timeframes,
        }


def _json_list(value: Any) -> list:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError):
            return []
    return value if isinstance(value, list) else []


def _gamma_market(payload: Any) -> dict:
    if isinstance(payload, list):
        payload = payload[0] if payload else None
    if not isinstance(payload, dict):
        return {}
    markets = payload.get("markets") or []
    market = markets[0] if markets else payload
    return market if isinstance(market, dict) else {}


def _closed_flag(value: Any) -> bool:
    if value is True:
        return True
    return isinstance(value, str) and value.strip().lower() == "true"


def winner_from_clob_market(payload: Any, known: set[str] | None) -> str | None:
    """CLOB is official only when the market is closed and one token won.

    A winner flag on an still-open market is ignored. If flags are absent,
    payout numerators aligned with the token list are accepted the same way.
    ``known=None`` means only one token is known (a window rebuilt from the
    ledger), so the official name is accepted instead of cross-checked.
    """
    if not isinstance(payload, dict) or not _closed_flag(payload.get("closed")):
        return None
    tokens = [token for token in (payload.get("tokens") or []) if isinstance(token, dict)]
    flagged = []
    for token in tokens:
        if token.get("winner") is True:
            name = str(token.get("outcome") or "")
            if known is None or name in known:
                flagged.append(name)
    if len(flagged) == 1:
        return flagged[0]
    if flagged:
        return None
    nums = payload.get("payout_numerators")
    if nums is None:
        nums = payload.get("payoutNumerators")
    if not isinstance(nums, list) or len(nums) != len(tokens) or not tokens:
        return None
    amounts = []
    for raw in nums:
        try:
            amounts.append(int(raw))
        except (TypeError, ValueError):
            amounts.append(0)
    if not amounts or max(amounts) <= 0 or amounts.count(max(amounts)) != 1:
        return None
    name = str(tokens[amounts.index(max(amounts))].get("outcome") or "")
    if known is not None and name not in known:
        return None
    return name


def winner_from_gamma_market(market: Any, known: set[str] | None) -> str | None:
    """Gamma is official only when closed and its protocol-specific resolution state is final.

    Outcome prices must be exactly 1 and 0. A live price such as 0.995 is not
    a settlement, and neither is a data-api resolutions row.
    """
    if not isinstance(market, dict):
        return None
    closed = _closed_flag(market.get("closed"))
    uma_status = str(market.get("umaResolutionStatus") or "").strip().lower()
    v2_status = str(market.get("resolutionStatus") or "").strip().lower()
    # V2 resolutionStatus is itself the protocol's final state; legacy UMA
    # statuses are trusted only together with the closed flag.
    v2_resolved = v2_status == "resolved"
    uma_resolved = closed and uma_status in {"resolved", "settled"}
    if not (v2_resolved or uma_resolved):
        return None
    outcomes = _json_list(market.get("outcomes"))
    prices = _json_list(market.get("outcomePrices"))
    if not outcomes or len(outcomes) != len(prices):
        return None
    winner = None
    for name, raw in zip(outcomes, prices):
        try:
            price = Decimal(str(raw))
        except (ArithmeticError, ValueError):
            return None
        if price == 1:
            if winner is not None:
                return None
            winner = str(name)
        elif price != 0:
            return None
    if known is not None and winner not in known:
        return None
    return winner


def payouts_from_gamma_market(market: Any, known: set[str] | None) -> dict[str, Decimal] | None:
    """Gamma payout fractions are authoritative only after official resolution."""
    if not isinstance(market, dict):
        return None
    closed = _closed_flag(market.get("closed"))
    uma_status = str(market.get("umaResolutionStatus") or "").strip().lower()
    v2_status = str(market.get("resolutionStatus") or "").strip().lower()
    v2_resolved = v2_status == "resolved"
    uma_resolved = closed and uma_status in {"resolved", "settled"}
    if not (v2_resolved or uma_resolved):
        return None
    outcomes = _json_list(market.get("outcomes"))
    prices = _json_list(market.get("outcomePrices"))
    if not outcomes or len(outcomes) != len(prices) or len(set(map(str, outcomes))) != len(outcomes):
        return None
    if known is not None and not set(map(str, outcomes)).issubset(known):
        return None
    result: dict[str, Decimal] = {}
    total = _ZERO
    for name, raw in zip(outcomes, prices):
        try:
            payout = Decimal(str(raw))
        except (ArithmeticError, ValueError):
            return None
        if not payout.is_finite() or payout < 0 or payout > 1:
            return None
        result[str(name)] = payout
        total += payout
    if abs(total - D("1")) > D("0.000001"):
        return None
    return result


def payouts_from_clob_market(payload: Any, known: set[str] | None) -> dict[str, Decimal] | None:
    """CLOB payout numerators/winner flags for a closed market, including splits."""
    if not isinstance(payload, dict) or not _closed_flag(payload.get("closed")):
        return None
    tokens = [token for token in (payload.get("tokens") or []) if isinstance(token, dict)]
    if not tokens:
        return None
    names = [str(token.get("outcome") or "") for token in tokens]
    if any(not name for name in names) or len(set(names)) != len(names):
        return None
    if known is not None and not set(names).issubset(known):
        return None
    nums = payload.get("payout_numerators")
    if nums is None:
        nums = payload.get("payoutNumerators")
    if isinstance(nums, list) and len(nums) == len(tokens):
        try:
            amounts = [int(value) for value in nums]
        except (TypeError, ValueError):
            return None
        if any(value < 0 for value in amounts):
            return None
        denominator = sum(amounts)
        if denominator <= 0:
            return None
        return {name: Decimal(value) / Decimal(denominator) for name, value in zip(names, amounts)}
    flagged = [name for name, token in zip(names, tokens) if token.get("winner") is True]
    if len(flagged) == 1:
        winner = flagged[0]
        return {name: D("1") if name == winner else D("0") for name in names}
    return None


def winner_from_payouts(payouts: list, outcomes: list[str]) -> str | None:
    """Oracle payouts are base units (1_000_000 = $1 per share), not 0/1 flags.

    The winning outcome is the index with the strictly highest positive payout.
    """
    if not payouts or not outcomes:
        return None
    amounts = []
    for raw in payouts:
        try:
            amounts.append(int(raw))
        except (TypeError, ValueError):
            amounts.append(0)
    if not amounts or max(amounts) <= 0:
        return None
    index = max(range(len(amounts)), key=lambda i: amounts[i])
    if index >= len(outcomes):
        return None
    return outcomes[index]
