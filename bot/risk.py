"""Capital limits for PAPER copies.

All functions are pure: the engine passes in the numbers, this module answers
"how many dollars may this BUY/SPLIT spend, and which limit binds". Reason
codes are stable machine strings stored in the ledger; the Telegram layer
translates them for people.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, ROUND_DOWN

from .accounting import usdc
from .fees import taker_fee_usdc

_ZERO = Decimal(0)
SHARE_STEP = Decimal("0.01")

# Machine reason codes (stored in ledger rows). Order = display priority.
REASON_CASH = "not enough cash"
REASON_RESERVE = "adaptive cash reserve"
REASON_TRADE = "trade cap"
REASON_MARKET = "window cap"
REASON_EXPOSURE = "exposure cap"


@dataclass(frozen=True)
class Budget:
    amount: Decimal          # dollars this order may spend, fees included
    binding: str             # reason code of the tightest limit
    limits: dict[str, Decimal]


def buy_budget(
    *,
    cash: Decimal,
    equity: Decimal,
    market_cost: Decimal,
    exposure: Decimal,
    reserve_pct: Decimal = _ZERO,
    trade_pct: Decimal = _ZERO,
    trade_usd: Decimal = _ZERO,
    market_pct: Decimal = _ZERO,
    market_usd: Decimal = _ZERO,
    exposure_pct: Decimal = _ZERO,
    exposure_usd: Decimal = _ZERO,
) -> Budget:
    """Dollars a new BUY/SPLIT may spend now. Zero/negative inputs disable a limit.

    ``equity`` is a conservative lower bound (cash + reserved + freshly marked
    lots). Percentages are of that equity. Every limit is non-negative.
    """
    equity = max(_ZERO, Decimal(equity))
    limits: dict[str, Decimal] = {REASON_CASH: max(_ZERO, Decimal(cash))}
    if reserve_pct > 0:
        limits[REASON_RESERVE] = max(_ZERO, Decimal(cash) - equity * Decimal(reserve_pct) / 100)
    trade = [v for v in (equity * Decimal(trade_pct) / 100 if trade_pct > 0 else None,
                         Decimal(trade_usd) if trade_usd > 0 else None) if v is not None]
    if trade:
        limits[REASON_TRADE] = max(_ZERO, min(trade))
    market = [v for v in (equity * Decimal(market_pct) / 100 if market_pct > 0 else None,
                          Decimal(market_usd) if market_usd > 0 else None) if v is not None]
    if market:
        limits[REASON_MARKET] = max(_ZERO, min(market) - Decimal(market_cost))
    total = [v for v in (equity * Decimal(exposure_pct) / 100 if exposure_pct > 0 else None,
                         Decimal(exposure_usd) if exposure_usd > 0 else None) if v is not None]
    if total:
        limits[REASON_EXPOSURE] = max(_ZERO, min(total) - Decimal(exposure))
    binding = min(limits, key=lambda name: limits[name])
    return Budget(amount=usdc(limits[binding]), binding=binding, limits=limits)


def clip_levels(
    levels: list[tuple[Decimal, Decimal]],
    budget: Decimal,
    fee_rate: Decimal,
    fee_exponent: Decimal = Decimal(1),
    step: Decimal = SHARE_STEP,
) -> list[tuple[Decimal, Decimal]]:
    """Largest prefix of book levels whose notional + taker fee fits ``budget``.

    Sizes are floored to ``step``; the result never spends more than budget.
    """
    remaining = Decimal(budget)
    out: list[tuple[Decimal, Decimal]] = []
    for price, size in levels:
        if remaining <= 0:
            break
        cost = usdc(price * size) + taker_fee_usdc(size, price, fee_rate, fee_exponent)
        if cost <= remaining:
            out.append((price, size))
            remaining -= cost
            continue
        # Partial level: shares that fit, floored to the step, then shrink
        # until the rounded fee fits too.
        per_share = price + Decimal(fee_rate) * price * (1 - price) if fee_rate > 0 else price
        qty = (remaining / per_share / step).to_integral_value(rounding=ROUND_DOWN) * step if per_share > 0 else _ZERO
        qty = min(qty, size)
        while qty > 0 and usdc(price * qty) + taker_fee_usdc(qty, price, fee_rate, fee_exponent) > remaining:
            qty -= step
        if qty > 0:
            out.append((price, qty))
        break
    return out


def spread_of(bids: list[tuple[Decimal, Decimal]], asks: list[tuple[Decimal, Decimal]]) -> Decimal | None:
    if not bids or not asks:
        return None
    return min(px for px, _ in asks) - max(px for px, _ in bids)
