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
    # Real orders reach and leave the CLOB with a delay (API round trip).
    # An order counts as resting from placed_at + latency until
    # cancel_ts + latency, so a cancel cannot dodge a print it would not
    # have dodged with real money.
    latency_s: float = 0.0
    # Request counters (a real CLOB API rate-limits placements and cancels).
    placed_count: int = 0
    cancel_count: int = 0
    # Ghosts freed early (stream showed no possible match), kept for a while:
    # if the slow tape later shows a print that could have filled one, the
    # stream missed it. Counted, never booked (the cash is already free).
    released: dict[str, Resting] = field(default_factory=dict)
    release_misses: int = 0
    RELEASE_WATCH_S = 120.0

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
        self.placed_count += 1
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

    def observe_level(self, order_id: str, level_size: Decimal, now: float, grace_s: float) -> None:
        """Conservative queue: size that shows up at our price soon after we
        placed is assumed to be ahead of us.

        Our view of the book is a fraction of a second old and faster bots
        place in the same instant, so 'first at a new price' is not something
        we can claim with real money. Anything at our level within
        ``grace_s`` of placement counts as ahead of us.
        """
        order = self.orders.get(order_id)
        if order is None or now - order.placed_at > grace_s:
            return
        size = D(level_size)
        if size > order.queue_ahead:
            order.queue_ahead = size
            order.queue_at_placement = max(order.queue_at_placement, size)

    def cancel(self, order_id: str) -> None:
        order = self.orders.pop(order_id, None)
        if order is None:
            return
        # The tape lags the cancel. Keep the order and its cash lock until
        # prints from the resting interval have had time to arrive.
        order.cancel_ts = time.time()
        self.cancel_count += 1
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

    def release_ghost(self, order_id: str) -> bool:
        """Drop a cancelled order that provably cannot fill and return its cash."""
        order = self.ghosts.pop(order_id, None)
        if order is None:
            return False
        self.portfolio.unlock(order_id)
        now = time.time()
        for old_id, old in list(self.released.items()):
            if old.cancel_ts is not None and now > old.cancel_ts + self.RELEASE_WATCH_S + 60:
                self.released.pop(old_id, None)
        self.released[order_id] = order
        return True

    def _resting_at(self, order: Resting, ts: float, precise: bool) -> bool:
        """Was the order on the book when the trade matched?

        ``precise``: ``ts`` is the exchange's match time (stream, ms).
        Otherwise it is the tape's whole-second block time: anything in the
        second we joined is history, and the second of the cancel counts.
        """
        lat = max(0.0, float(self.latency_s))
        if precise:
            return (ts >= order.placed_at + lat
                    and (order.cancel_ts is None or ts <= order.cancel_ts + lat))
        return (ts >= math.ceil(order.placed_at + lat)
                and (order.cancel_ts is None or ts <= math.floor(order.cancel_ts + lat)))

    def _check_released(self, token_id: str, price: Decimal, size: Decimal, taker_side: str, ts: float,
                        precise: bool = False) -> None:
        """A print that would have filled an order the early release freed.

        Judged by the account's own fill rule (``apply_trade_print``, with this
        account's trade-through setting and the order's queue), so a print
        that could not have filled it — a sale below our bid on the cautious
        account, or one the queue ahead of us absorbs — is not a miss.
        """
        lat = max(0.0, float(self.latency_s))
        for order_id, order in list(self.released.items()):
            if order.cancel_ts is not None and ts > order.cancel_ts + lat + self.RELEASE_WATCH_S:
                self.released.pop(order_id, None)
                continue
            if order.token_id != token_id or not self._resting_at(order, ts, precise):
                continue
            queue, got = apply_trade_print(
                queue_ahead=order.queue_ahead, remaining=order.remaining, our_price=order.price,
                trade_price=price, trade_size=size, taker_side=taker_side,
                trade_through=self.trade_through,
            )
            order.queue_ahead = queue
            if got > 0:
                self.release_misses += 1
                self.released.pop(order_id, None)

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
        precise: bool = False,
    ) -> list[Fill]:
        """Fill resting bids from one public print, as the real book would.

        The print's size is shared: a seller who sold ``size`` shares cannot
        fill more than ``size`` of ours in total. Our bids take it in book
        priority — best price first, then the earliest placed. A ghost
        (cancelled, lock still held) fills only while it was resting:
        placed_at + latency <= match time <= cancel_ts + latency. ``precise``
        means ``trade_ts`` is the exchange's match time from the stream;
        otherwise it is the tape's whole-second block time (see _resting_at).
        """
        fills: list[Fill] = []
        if trade_ts is None:
            return fills
        ts = float(trade_ts)
        if self.released:
            self._check_released(token_id, price, size, taker_side, ts, precise)
        left = D(size)
        candidates = [
            o for o in list(self.orders.values()) + list(self.ghosts.values())
            if o.token_id == token_id and o.remaining > 0 and self._resting_at(o, ts, precise)
        ]
        candidates.sort(key=lambda o: (-o.price, o.placed_at))
        for order in candidates:
            if left <= 0:
                # Our better bids took the whole print: with real money this
                # seller never reached the lower level, so its queue stays.
                break
            placed_at = order.placed_at
            queue_at_placement = order.queue_at_placement
            queue, got = apply_trade_print(
                queue_ahead=order.queue_ahead,
                remaining=order.remaining,
                our_price=order.price,
                trade_price=price,
                trade_size=left,
                taker_side=taker_side,
                trade_through=self.trade_through,
            )
            order.queue_ahead = queue
            if got <= 0:
                continue
            left -= got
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
                    book="through" if D(price) < order.price - Decimal("0.0005") else "level",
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
