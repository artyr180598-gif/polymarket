"""Paper broker for the simulated maker ladder.

PAPER-only: this module contains no exchange client, no signing and no
network order submission. Paper orders never cross the spread.
"""

from __future__ import annotations

import logging
import math
import time
import uuid
from dataclasses import dataclass, field
from decimal import Decimal

from .accounting import D, Portfolio
from .books import apply_trade_print
from .fees import taker_fee_usdc

log = logging.getLogger(__name__)

_ZERO = Decimal(0)


@dataclass
class Fill:
    order_id: str
    outcome: str
    shares: Decimal
    price: Decimal
    fee: Decimal
    role: str
    placed_at: float = 0.0
    queue_ahead: Decimal = _ZERO
    book: str = ""
    trade_ts: float = 0.0  # time of the public print that filled us


@dataclass
class Resting:
    order_id: str
    outcome: str
    token_id: str
    price: Decimal
    remaining: Decimal
    original: Decimal
    queue_ahead: Decimal
    placed_at: float = 0.0
    queue_at_placement: Decimal = _ZERO
    prev_level: Decimal | None = None
    seen_book: bool = False
    cancel_ts: float | None = None


@dataclass
class PaperBroker:
    portfolio: Portfolio
    orders: dict[str, Resting] = field(default_factory=dict)
    ghosts: dict[str, Resting] = field(default_factory=dict)
    # Fill a resting bid from maker BUY prints below its price (see
    # books.apply_trade_print). On for the maker strategy.
    trade_through: bool = False

    def place(
        self,
        *,
        outcome: str,
        token_id: str,
        price: Decimal,
        shares: Decimal,
        best_ask: Decimal | None,
        bid_size_at_price: Decimal,
    ) -> str | None:
        price = D(price)
        shares = D(shares)
        if shares <= 0 or price <= 0 or price >= 1:
            return None
        if best_ask is not None and price >= D(best_ask):
            return None
        notional = price * shares  # maker fee is 0
        order_id = uuid.uuid4().hex[:12]
        if not self.portfolio.lock(order_id, notional):
            return None
        self.orders[order_id] = Resting(
            order_id=order_id,
            outcome=outcome,
            token_id=token_id,
            price=price,
            remaining=shares,
            original=shares,
            queue_ahead=D(bid_size_at_price),
            placed_at=time.time(),
            queue_at_placement=D(bid_size_at_price),
            prev_level=D(bid_size_at_price),
            seen_book=True,
        )
        return order_id

    def cancel(self, order_id: str) -> None:
        order = self.orders.pop(order_id, None)
        if order is None:
            return
        # The tape lags the cancel. Keep the order and its cash lock until
        # prints from the resting interval have had time to arrive.
        order.cancel_ts = time.time()
        self.ghosts[order.order_id] = order

    def release_expired_ghosts(
        self,
        now: float,
        settle_s: float,
        *,
        settled_tape_ts: float | None = None,
        token_ids: set[str] | None = None,
    ) -> list[str]:
        """Return locks for ghosts the tape can no longer fill.

        Both of these must hold, unless the hard cap has been reached:

        (a) ``now >= cancel_ts + settle + 4s``
        (b) the newest settled print on this window is strictly after
            ``floor(cancel_ts)`` — the tape has moved past the cancel second.

        The public tape lags the cancel (median ~5s, sometimes minutes).
        Releasing on the clock alone drops fills that have not been polled
        yet. After the window ends no newer print arrives, so (b) can stay
        false forever. The cap at ``cancel_ts + 60s`` releases those ghosts
        so resolution is not stuck.
        """
        hold = float(settle_s) + 4.0
        released: list[str] = []
        for order_id, order in list(self.ghosts.items()):
            if token_ids is not None and order.token_id not in token_ids:
                continue
            if order.cancel_ts is None:
                continue
            capped = now >= order.cancel_ts + 60.0
            aged = now >= order.cancel_ts + hold
            caught_up = (
                settled_tape_ts is not None
                and settled_tape_ts > math.floor(order.cancel_ts)
            )
            if not capped and not (aged and caught_up):
                continue
            self.ghosts.pop(order_id, None)
            self.portfolio.unlock(order_id)
            released.append(order_id)
        return released

    def cancel_all(self) -> None:
        for order_id in list(self.orders):
            self.cancel(order_id)

    def on_trade(
        self,
        token_id: str,
        price: Decimal,
        size: Decimal,
        taker_side: str,
        trade_ts: float | None = None,
    ) -> list[Fill]:
        """Fill only from a trade print at our price after we joined the book.

        A ghost (cancelled, lock still held) fills only while it was resting:
        ceil(placed_at) <= ts <= floor(cancel_ts).
        """
        fills: list[Fill] = []
        for order in list(self.orders.values()) + list(self.ghosts.values()):
            if order.token_id != token_id or order.remaining <= 0:
                continue
            # Timestamps are whole seconds. The queue snapshot already
            # includes prints from the second we joined, so anything strictly
            # before the next second is history, not a new fill.
            if trade_ts is None:
                continue
            ts = float(trade_ts)
            if ts < math.ceil(order.placed_at):
                continue
            if order.cancel_ts is not None and ts > math.floor(order.cancel_ts):
                continue
            placed_at = order.placed_at
            queue_at_placement = order.queue_at_placement
            queue, got = apply_trade_print(
                queue_ahead=order.queue_ahead,
                remaining=order.remaining,
                our_price=order.price,
                trade_price=price,
                trade_size=size,
                taker_side=taker_side,
                trade_through=self.trade_through,
            )
            order.queue_ahead = queue
            if got <= 0:
                continue
            order.remaining -= got
            fills.append(
                Fill(
                    order_id=order.order_id,
                    outcome=order.outcome,
                    shares=got,
                    price=order.price,
                    fee=_ZERO,
                    role="MAKER",
                    placed_at=placed_at,
                    queue_ahead=queue_at_placement,
                    trade_ts=ts,
                )
            )
            if order.remaining <= Decimal("0.0000005"):
                # The lock stays until buy_fill spends it.
                self.orders.pop(order.order_id, None)
                self.ghosts.pop(order.order_id, None)
        return fills

    def open_orders(self) -> list[Resting]:
        return list(self.orders.values())


def quote_taker_fee(shares: Decimal, price: Decimal, fee_rate: Decimal, exponent: Decimal = Decimal(1)) -> Decimal:
    """Kept so a taker path cannot forget the curve. The strategy does not take."""
    return taker_fee_usdc(shares, price, fee_rate, exponent)
