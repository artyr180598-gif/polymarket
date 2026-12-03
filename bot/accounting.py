"""Cash, collateral locks, positions, and PnL.

Identities (USDC, 6 decimal places):

    equity = free_cash + reserved_collateral + mark_to_market
    unrealized = equity − initial_cash − realized
    realized includes fees and gas exactly once

A buy moves USDC out of free cash (or out of the order's reserved collateral)
into a share lot. A merge burns equal Up and Down shares and returns $1 per
pair. A redeem pays the official payout (winner $1, loser $0) and drops the
lot. Fees are charged on the fill, never again at merge or redeem.

Marks are caller-supplied (best bid). There is no hidden spot model here.
"""

from __future__ import annotations

import time as _time
import uuid as _uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP

USDC = Decimal("0.000001")
SHARE = Decimal("0.000001")
_ONE = Decimal(1)
_ZERO = Decimal(0)


def D(value: Decimal | int | str | float) -> Decimal:
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


def usdc(value: Decimal) -> Decimal:
    return value.quantize(USDC, rounding=ROUND_HALF_UP)


def shares_q(value: Decimal) -> Decimal:
    return value.quantize(SHARE, rounding=ROUND_DOWN)


def floor_to_step(value: Decimal, step: Decimal) -> Decimal:
    if step <= 0:
        return shares_q(value)
    units = (value / step).to_integral_value(rounding=ROUND_DOWN)
    return units * step


@dataclass
class Lot:
    shares: Decimal = _ZERO
    cost: Decimal = _ZERO  # USDC paid for these shares, excluding fees
    fees: Decimal = _ZERO

    def avg_price(self) -> Decimal:
        if self.shares <= 0:
            return _ZERO
        return (self.cost / self.shares).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)


@dataclass
class MarketBook:
    """One condition (one up/down window)."""

    slug: str
    condition_id: str
    asset: str
    timeframe: str
    outcomes: dict[str, Lot] = field(default_factory=dict)
    # Realized USDC already booked for this market (merges + redeem).
    realized: Decimal = _ZERO
    resolved: bool = False
    winner: str = ""
    closed: bool = False
    closed_ts: float = 0.0

    def lot(self, outcome: str) -> Lot:
        lot = self.outcomes.get(outcome)
        if lot is None:
            lot = Lot()
            self.outcomes[outcome] = lot
        return lot

    def cost_basis(self) -> Decimal:
        return usdc(sum((lot.cost for lot in self.outcomes.values()), _ZERO))

    def open_shares(self) -> Decimal:
        return sum((lot.shares for lot in self.outcomes.values()), _ZERO)


@dataclass
class Portfolio:
    initial_cash: Decimal
    cash: Decimal
    reserved: Decimal = _ZERO
    realized: Decimal = _ZERO
    fees_paid: Decimal = _ZERO
    gas_paid: Decimal = _ZERO
    maker_rebates: Decimal = _ZERO
    taker_rebates: Decimal = _ZERO
    liquidity_rewards: Decimal = _ZERO
    locks: dict[str, Decimal] = field(default_factory=dict)
    markets: dict[str, MarketBook] = field(default_factory=dict)
    day_key: str = ""
    day_baseline: Decimal = _ZERO
    # Uncommitted journal entries. The engine drains them into the SQLite
    # ``journal`` table in the same transaction as the portfolio snapshot.
    journal: list[dict] = field(default_factory=list, repr=False, compare=False)
    journal_source: str = field(default="", repr=False, compare=False)

    # ---- journal ---------------------------------------------------------

    def _journal(self, op: str, *, slug: str = "", cash: Decimal = _ZERO,
                 reserved: Decimal = _ZERO, realized: Decimal = _ZERO,
                 fees: Decimal = _ZERO, gas: Decimal = _ZERO,
                 lots: list[tuple[str, Decimal, Decimal, Decimal]] | None = None,
                 initial: Decimal = _ZERO, **extra) -> None:
        """Append one exact, replayable delta. ``lots``: (outcome, Δshares, Δcost, Δfees)."""
        entry = {
            "id": _uuid.uuid4().hex,
            "ts": _time.time(),
            "op": op,
            "source": self.journal_source,
            "slug": slug,
            "cash": str(cash),
            "reserved": str(reserved),
            "realized": str(realized),
            "fees": str(fees),
            "gas": str(gas),
            "initial": str(initial),
            "lots": [[name, str(ds), str(dc), str(df)] for name, ds, dc, df in (lots or [])],
        }
        for key, value in extra.items():
            entry[key] = str(value) if isinstance(value, Decimal) else value
        self.journal.append(entry)

    def take_journal(self) -> list[dict]:
        entries, self.journal = self.journal, []
        return entries

    def restore_journal(self, entries: list[dict]) -> None:
        """Put back entries whose commit failed, ahead of newer ones."""
        self.journal = list(entries) + self.journal

    @contextmanager
    def source(self, name: str):
        """Attribute every journal entry inside the block to ``name``."""
        previous = self.journal_source
        self.journal_source = str(name or "")
        try:
            yield
        finally:
            self.journal_source = previous

    def opening_entry(self) -> dict:
        """A full state snapshot used as the journal starting point."""
        return {
            "id": _uuid.uuid4().hex,
            "ts": _time.time(),
            "op": "OPENING",
            "source": "snapshot",
            "slug": "",
            "initial_cash": str(self.initial_cash),
            "cash": str(self.cash),
            "reserved": str(self.reserved),
            "realized": str(self.realized),
            "fees": str(self.fees_paid),
            "gas": str(self.gas_paid),
            "positions": {
                slug: {
                    name: [str(lot.shares), str(lot.cost), str(lot.fees)]
                    for name, lot in book.outcomes.items()
                    if lot.shares or lot.cost or lot.fees
                }
                for slug, book in self.markets.items()
            },
        }

    def check_invariants(self) -> list[str]:
        """Return human-readable violations of the accounting identities.

        Book-value identity (exact for every operation this class performs):
            cash + reserved + Σ(lot.cost + lot.fees) = initial_cash + realized
        """
        problems: list[str] = []
        tol = Decimal("0.000001")
        if self.cash < -tol:
            problems.append(f"свободные деньги отрицательные: {self.cash}")
        if self.reserved < -tol:
            problems.append(f"резерв отрицательный: {self.reserved}")
        locked = usdc(sum(self.locks.values(), _ZERO))
        if abs(locked - self.reserved) > tol:
            problems.append(f"резерв {self.reserved} не равен сумме залогов {locked}")
        held = _ZERO
        for slug, book in self.markets.items():
            for name, lot in book.outcomes.items():
                if lot.shares < 0 or lot.cost < 0 or lot.fees < 0:
                    problems.append(f"отрицательный лот {slug} {name}: {lot.shares} шт, {lot.cost}, {lot.fees}")
                held += lot.cost + lot.fees
        left = usdc(self.cash + self.reserved + held)
        right = usdc(self.initial_cash + self.realized)
        if abs(left - right) > tol:
            problems.append(
                f"баланс не сходится: деньги+резерв+стоимость позиций {left} ≠ "
                f"старт+реализованный результат {right} (разница {usdc(left - right)})"
            )
        return problems

    def __post_init__(self) -> None:
        self.initial_cash = usdc(D(self.initial_cash))
        self.cash = usdc(D(self.cash))
        self.reserved = usdc(D(self.reserved))
        self.realized = usdc(D(self.realized))
        self.fees_paid = usdc(D(self.fees_paid))
        self.gas_paid = usdc(D(self.gas_paid))
        self.maker_rebates = usdc(D(self.maker_rebates))
        self.taker_rebates = usdc(D(self.taker_rebates))
        self.liquidity_rewards = usdc(D(self.liquidity_rewards))
        self.day_baseline = usdc(D(self.day_baseline)) if self.day_key else self.initial_cash
        if not self.day_key:
            self.day_key = _utc_day()
            self.day_baseline = self.initial_cash

    def market(self, slug: str, condition_id: str, asset: str, timeframe: str) -> MarketBook:
        book = self.markets.get(slug)
        if book is None:
            book = MarketBook(slug=slug, condition_id=condition_id, asset=asset, timeframe=timeframe)
            self.markets[slug] = book
        return book
 
    def import_open_position(
        self,
        *,
        slug: str,
        condition_id: str,
        asset: str,
        timeframe: str,
        outcome: str,
        shares: Decimal,
        current_value: Decimal,
    ) -> None:
        """Seed an already-open wallet holding at its current snapshot value.

        The pre-snapshot PnL is intentionally excluded from the new experiment:
        current value is the opening lot basis. Imported holdings consume the
        same amount of PAPER cash, keeping total opening equity equal to
        BANKROLL_USD rather than creating artificial capital.
        """
        qty = shares_q(D(shares))
        value = usdc(D(current_value))
        if not slug or not condition_id or not outcome or qty <= 0 or value < 0:
            raise ValueError("invalid imported open position")
        if value > self.cash:
            raise ValueError("imported positions exceed available PAPER bankroll")
        self.cash = usdc(self.cash - value)
        book = self.market(slug, condition_id, asset, timeframe)
        if book.closed and not book.resolved:
            book.closed = False
        lot = book.lot(outcome)
        lot.shares = shares_q(lot.shares + qty)
        lot.cost = usdc(lot.cost + value)
        self._journal("IMPORT", slug=slug, cash=-value, lots=[(outcome, qty, value, _ZERO)],
                      condition_id=condition_id, asset=asset, timeframe=timeframe)

    def lock(self, order_id: str, amount: Decimal) -> bool:
        """Reserve collateral for a resting buy. Equity does not change."""
        amount = usdc(amount)
        if amount <= 0 or order_id in self.locks:
            return False
        if self.cash < amount:
            return False
        self.cash = usdc(self.cash - amount)
        self.reserved = usdc(self.reserved + amount)
        self.locks[order_id] = amount
        # Not journaled: a lock only moves money between free cash and the
        # reserve (their sum is unchanged), and makers place/cancel thousands
        # of orders a day. reserved == Σ locks is checked as an invariant.
        return True

    def unlock(self, order_id: str) -> Decimal:
        amount = self.locks.pop(order_id, _ZERO)
        if amount <= 0:
            return _ZERO
        self.reserved = usdc(self.reserved - amount)
        self.cash = usdc(self.cash + amount)
        return amount

    def buy_fill(
        self,
        *,
        slug: str,
        condition_id: str,
        asset: str,
        timeframe: str,
        outcome: str,
        shares: Decimal,
        price: Decimal,
        fee: Decimal,
        order_id: str = "",
    ) -> Decimal:
        """Apply a buy fill. Returns the USDC spent (notional + fee).

        If ``order_id`` has a lock, the spend is taken from that lock first.
        """
        qty = shares_q(D(shares))
        px = D(price)
        fee_usdc = usdc(D(fee))
        if qty <= 0 or px <= 0 or px >= 1:
            raise ValueError("fill must have positive shares and a price inside (0, 1)")
        notional = usdc(qty * px)
        spend = usdc(notional + fee_usdc)
        locked = self.locks.get(order_id, _ZERO) if order_id else _ZERO
        take_lock = min(locked, spend)
        extra = usdc(spend - take_lock)
        if extra > self.cash + Decimal("0.0000005"):
            raise ValueError("not enough free USDC for this fill")
        if order_id and take_lock > 0:
            left = usdc(locked - take_lock)
            self.reserved = usdc(self.reserved - take_lock)
            if left <= 0:
                self.locks.pop(order_id, None)
            else:
                self.locks[order_id] = left
        if extra > 0:
            self.cash = usdc(self.cash - extra)
        book = self.market(slug, condition_id, asset, timeframe)
        # A flat merge used to close the window. A later fill then vanished
        # from positions and equity. Reopen until the oracle resolves it.
        if book.closed and not book.resolved:
            book.closed = False
        lot = book.lot(outcome)
        lot.shares = shares_q(lot.shares + qty)
        lot.cost = usdc(lot.cost + notional)
        lot.fees = usdc(lot.fees + fee_usdc)
        self.fees_paid = usdc(self.fees_paid + fee_usdc)
        self._journal("BUY", slug=slug, cash=-extra, reserved=-take_lock, fees=fee_usdc,
                      lots=[(outcome, qty, notional, fee_usdc)], price=px,
                      condition_id=condition_id, asset=asset, timeframe=timeframe,
                      order_id=order_id)
        return spend

    def merge(self, slug: str, pairs: Decimal, gas: Decimal = _ZERO) -> Decimal:
        """Burn ``pairs`` of a complete set, return $1 each.

        Polymarket complete sets are binary (Up/Down, Yes/No). The lots are
        taken by name from the book instead of hardcoding Up/Down, which is
        what lets the copier mirror non up/down markets without a second
        accounting path.
        """
        book = self.markets.get(slug)
        if book is None:
            return _ZERO
        qty = shares_q(D(pairs))
        lots = [lot for lot in book.outcomes.values() if lot.shares > 0]
        if qty <= 0 or len(lots) < 2 or any(lot.shares < qty for lot in lots):
            raise ValueError("not enough of every outcome to merge")
        gas_usdc = usdc(D(gas))
        if gas_usdc > usdc(self.cash + qty):
            raise ValueError("not enough cash for gas")
        names = [name for name, lot in book.outcomes.items() if lot.shares > 0]
        taken = [_take_exact(lot, qty) for lot in lots]
        self.cash = usdc(self.cash + qty - gas_usdc)  # qty complete sets × $1
        self.gas_paid = usdc(self.gas_paid + gas_usdc)
        pnl = usdc(qty - sum((cost + fee for cost, fee, _removed in taken), _ZERO) - gas_usdc)
        self.realized = usdc(self.realized + pnl)
        book.realized = usdc(book.realized + pnl)
        self._journal("MERGE", slug=slug, cash=usdc(qty - gas_usdc), realized=pnl, gas=gas_usdc,
                      lots=[(name, -removed, -cost, -fee) for name, (cost, fee, removed) in zip(names, taken)])
        return pnl

    def sell_fill(
        self,
        *,
        slug: str,
        condition_id: str,
        asset: str,
        timeframe: str,
        outcome: str,
        shares: Decimal,
        price: Decimal,
        fee: Decimal,
    ) -> Decimal:
        """Sell shares we hold. Proceeds enter cash. The buy fee is realized here."""
        qty = shares_q(D(shares))
        px = D(price)
        if qty <= 0 or px <= 0 or px >= 1:
            raise ValueError("sell must have positive shares and a price inside (0, 1)")
        book = self.markets.get(slug)
        lot = book.lot(outcome) if book is not None else None
        if lot is None or lot.shares + SHARE < qty:
            raise ValueError("not enough shares to sell")
        qty = min(qty, lot.shares)
        proceeds = usdc(qty * px)
        fee_usdc = usdc(D(fee))
        if fee_usdc > usdc(self.cash + proceeds):
            raise ValueError("not enough cash for the sell fee")
        cost, released_fee, removed = _take_exact(lot, qty)
        self.cash = usdc(self.cash + proceeds - fee_usdc)
        self.fees_paid = usdc(self.fees_paid + fee_usdc)
        pnl = usdc(proceeds - cost - released_fee - fee_usdc)
        self.realized = usdc(self.realized + pnl)
        book.realized = usdc(book.realized + pnl)
        self._journal("SELL", slug=slug, cash=usdc(proceeds - fee_usdc), realized=pnl, fees=fee_usdc,
                      lots=[(outcome, -removed, -cost, -released_fee)], price=px)
        return pnl

    def split(
        self,
        *,
        slug: str,
        condition_id: str,
        asset: str,
        timeframe: str,
        pairs: Decimal,
        outcomes: tuple[str, str] | list[str] | None = None,
    ) -> Decimal:
        """Mint ``pairs`` of the complete set for $1 each. No fee.

        The two outcome names come from the market itself (``Yes``/``No`` is
        as valid as ``Up``/``Down``). Guessing them would create two lots the
        later redeem could not match.
        """
        qty = shares_q(D(pairs))
        if qty <= 0:
            raise ValueError("split needs a positive size")
        cost = usdc(qty)
        if cost > self.cash + Decimal("0.0000005"):
            raise ValueError("not enough cash to split")
        book = self.market(slug, condition_id, asset, timeframe)
        names = [str(name) for name in (outcomes or []) if str(name)]
        if len(names) < 2:
            names = [name for name, lot in book.outcomes.items() if lot.shares > 0]
        if len(names) < 2:
            names = ["Up", "Down"]
        first, second = names[0], names[1]
        self.cash = usdc(self.cash - cost)
        half = usdc(cost / 2)
        if book.closed and not book.resolved:
            book.closed = False
        up = book.lot(first)
        down = book.lot(second)
        up.shares = shares_q(up.shares + qty)
        down.shares = shares_q(down.shares + qty)
        up.cost = usdc(up.cost + half)
        down.cost = usdc(down.cost + (cost - half))
        self._journal("SPLIT", slug=slug, cash=-cost,
                      lots=[(first, qty, half, _ZERO), (second, qty, usdc(cost - half), _ZERO)],
                      condition_id=condition_id, asset=asset, timeframe=timeframe)
        return cost

    def redeem_outcome(self, slug: str, outcome: str, shares: Decimal, payout_per_share: Decimal, gas: Decimal = _ZERO) -> Decimal:
        """Burn only the copied quantity of one outcome, at the reported payout."""
        book = self.markets.get(slug)
        lot = book.outcomes.get(outcome) if book else None
        qty = shares_q(D(shares))
        rate = D(payout_per_share)
        gas_usdc = usdc(D(gas))
        if not lot or qty <= 0 or qty > lot.shares or rate < 0 or rate > 1 or gas_usdc < 0:
            raise ValueError("invalid redeem quantity or payout")
        payout = usdc(qty * rate)
        if gas_usdc > usdc(self.cash + payout):
            raise ValueError("not enough cash for redeem gas")
        cost, fee, removed = _take_exact(lot, qty)
        pnl = usdc(payout - cost - fee - gas_usdc)
        self.cash = usdc(self.cash + payout - gas_usdc)
        self.gas_paid = usdc(self.gas_paid + gas_usdc)
        self.realized = usdc(self.realized + pnl)
        book.realized = usdc(book.realized + pnl)
        self._journal("REDEEM", slug=slug, cash=usdc(payout - gas_usdc), realized=pnl, gas=gas_usdc,
                      lots=[(outcome, -removed, -cost, -fee)], payout_per_share=rate)
        if book.open_shares() <= 0:
            book.closed = True
            book.closed_ts = _time.time()
            book.resolved = True
            if rate == 1:
                book.winner = outcome
        return pnl

    def redeem(self, slug: str, winner: str, gas: Decimal = _ZERO) -> Decimal:
        """Settle every remaining share. Winner pays $1, every other outcome pays $0."""
        book = self.markets.get(slug)
        if book is None or book.resolved:
            return _ZERO
        payout = _ZERO
        released_cost = _ZERO
        released_fees = _ZERO
        lot_deltas: list[tuple[str, Decimal, Decimal, Decimal]] = []
        for name, lot in list(book.outcomes.items()):
            if lot.shares <= 0 and lot.cost <= 0 and lot.fees <= 0:
                continue
            if name == winner:
                payout += lot.shares  # $1 per share
            released_cost += lot.cost
            released_fees += lot.fees
            lot_deltas.append((name, -lot.shares, -lot.cost, -lot.fees))
        payout = usdc(payout)
        gas_usdc = usdc(D(gas))
        if gas_usdc > usdc(self.cash + payout):
            raise ValueError("not enough cash for redeem gas")
        for lot in book.outcomes.values():
            lot.shares = _ZERO
            lot.cost = _ZERO
            lot.fees = _ZERO
        self.cash = usdc(self.cash + payout - gas_usdc)
        self.gas_paid = usdc(self.gas_paid + gas_usdc)
        pnl = usdc(payout - released_cost - released_fees - gas_usdc)
        self.realized = usdc(self.realized + pnl)
        book.realized = usdc(book.realized + pnl)
        self._journal("SETTLE", slug=slug, cash=usdc(payout - gas_usdc), realized=pnl, gas=gas_usdc,
                      lots=lot_deltas, winner=winner)
        book.resolved = True
        book.winner = winner
        book.closed = True
        book.closed_ts = _time.time()
        return pnl

    def mark_value(self, marks: dict[tuple[str, str], Decimal]) -> Decimal:
        """marks: (slug, outcome) -> bid price in dollars per share."""
        total = _ZERO
        for slug, book in self.markets.items():
            if book.closed:
                continue
            for name, lot in book.outcomes.items():
                if lot.shares <= 0:
                    continue
                px = marks.get((slug, name))
                if px is None:
                    px = lot.avg_price()
                total += lot.shares * D(px)
        return usdc(total)

    def equity(self, marks: dict[tuple[str, str], Decimal] | None = None) -> Decimal:
        return usdc(self.cash + self.reserved + self.mark_value(marks or {}))

    def unrealized(self, marks: dict[tuple[str, str], Decimal] | None = None) -> Decimal:
        return usdc(self.equity(marks) - self.initial_cash - self.realized)

    def exposure_cost(self) -> Decimal:
        return usdc(sum((b.cost_basis() for b in self.markets.values() if not b.closed), _ZERO))

    def roll_day(self, equity_now: Decimal, now: datetime | None = None) -> None:
        key = _utc_day(now)
        if key != self.day_key:
            self.day_key = key
            self.day_baseline = usdc(equity_now)

    def day_pnl(self, equity_now: Decimal) -> Decimal:
        return usdc(D(equity_now) - self.day_baseline)

    def adjust_capital(self, amount: Decimal, *, allow_zero: bool = False) -> Decimal:
        """Add (or withdraw) virtual capital. Not income: realized is unchanged.

        initial_cash and cash move together, so the book-value identity and
        every PnL figure stay correct; return % is measured on the new base.
        """
        amount = usdc(D(amount))
        if amount == 0:
            return _ZERO
        if self.cash + amount < 0:
            raise ValueError("нельзя вывести больше свободных денег")
        if self.initial_cash + amount < 0 or (self.initial_cash + amount == 0 and not allow_zero):
            raise ValueError("стартовый капитал должен остаться положительным")
        self.cash = usdc(self.cash + amount)
        self.initial_cash = usdc(self.initial_cash + amount)
        self.day_baseline = usdc(self.day_baseline + amount)
        self._journal("CAPITAL", cash=amount, initial=amount)
        return amount

    def credit_income(self, kind: str, amount: Decimal) -> Decimal:
        """Book a rebate or liquidity reward as its own line.

        Cash and realized both increase, so unrealized does not move.
        ``kind`` is maker_rebate, taker_rebate, or reward.
        """
        amount = usdc(D(amount))
        if amount == 0:
            return _ZERO
        if kind not in ("maker_rebate", "taker_rebate", "reward"):
            raise ValueError(f"unknown income kind {kind}")
        self.cash = usdc(self.cash + amount)
        self.realized = usdc(self.realized + amount)
        self._journal("INCOME", cash=amount, realized=amount, kind=kind)
        if kind == "maker_rebate":
            self.maker_rebates = usdc(self.maker_rebates + amount)
        elif kind == "taker_rebate":
            self.taker_rebates = usdc(self.taker_rebates + amount)
        elif kind == "reward":
            self.liquidity_rewards = usdc(self.liquidity_rewards + amount)
        else:
            raise ValueError(f"unknown income kind {kind}")
        return amount

    def to_dict(self) -> dict:
        markets = {}
        for slug, book in self.markets.items():
            markets[slug] = {
                "condition_id": book.condition_id,
                "asset": book.asset,
                "timeframe": book.timeframe,
                "realized": str(book.realized),
                "resolved": book.resolved,
                "winner": book.winner,
                "closed": book.closed,
                "closed_ts": book.closed_ts,
                "outcomes": {
                    name: {"shares": str(lot.shares), "cost": str(lot.cost), "fees": str(lot.fees)}
                    for name, lot in book.outcomes.items()
                    if lot.shares > 0 or lot.cost > 0 or lot.fees > 0
                },
            }
        return {
            "initial_cash": str(self.initial_cash),
            "cash": str(self.cash),
            "reserved": str(self.reserved),
            "realized": str(self.realized),
            "fees_paid": str(self.fees_paid),
            "gas_paid": str(self.gas_paid),
            "maker_rebates": str(self.maker_rebates),
            "taker_rebates": str(self.taker_rebates),
            "liquidity_rewards": str(self.liquidity_rewards),
            "locks": {k: str(v) for k, v in self.locks.items()},
            "day_key": self.day_key,
            "day_baseline": str(self.day_baseline),
            "markets": markets,
        }

    @classmethod
    def from_dict(cls, raw: dict) -> "Portfolio":
        port = cls(
            initial_cash=D(raw["initial_cash"]),
            cash=D(raw["cash"]),
            reserved=D(raw.get("reserved") or 0),
            realized=D(raw.get("realized") or 0),
            fees_paid=D(raw.get("fees_paid") or 0),
            gas_paid=D(raw.get("gas_paid") or 0),
            maker_rebates=D(raw.get("maker_rebates") or 0),
            taker_rebates=D(raw.get("taker_rebates") or 0),
            liquidity_rewards=D(raw.get("liquidity_rewards") or 0),
            day_key=raw.get("day_key") or _utc_day(),
            day_baseline=D(raw.get("day_baseline") or raw["initial_cash"]),
        )
        port.locks = {k: D(v) for k, v in (raw.get("locks") or {}).items()}
        for slug, blob in (raw.get("markets") or {}).items():
            book = MarketBook(
                slug=slug,
                condition_id=blob.get("condition_id") or "",
                asset=blob.get("asset") or "",
                timeframe=blob.get("timeframe") or "",
                realized=D(blob.get("realized") or 0),
                resolved=bool(blob.get("resolved")),
                winner=blob.get("winner") or "",
                closed=bool(blob.get("closed")),
                closed_ts=float(blob.get("closed_ts") or 0),
            )
            for name, lot in (blob.get("outcomes") or {}).items():
                if not isinstance(lot, dict):
                    continue
                book.outcomes[name] = Lot(
                    shares=D(lot.get("shares") or 0),
                    cost=D(lot.get("cost") or 0),
                    fees=D(lot.get("fees") or 0),
                )
            port.markets[slug] = book
        return port

    def prune_closed(self, max_age_s: float = 3 * 86400, now: float | None = None) -> int:
        """Drop old finished markets from the snapshot.

        Realized PnL lives on the portfolio and in the ledger, so a closed
        market is only dead weight here. Without this the JSON snapshot grows
        by every market the bot ever saw, and each save gets slower.
        """
        if max_age_s <= 0:
            return 0
        cutoff = (now if now is not None else _time.time()) - float(max_age_s)
        dropped = 0
        for slug, book in list(self.markets.items()):
            if not book.resolved or not book.closed:
                continue
            if book.open_shares() > 0:
                continue
            stamp = book.closed_ts or 0.0
            if stamp <= 0:
                # Older snapshots have no stamp. Give them one now instead of
                # dropping history blindly.
                book.closed_ts = _time.time()
                continue
            if stamp < cutoff:
                self.markets.pop(slug, None)
                dropped += 1
        return dropped

    def close_if_finished(self, slug: str, *, ended: bool) -> None:
        """Close only after the window has ended, or once it is resolved.

        Merging the position flat in the middle of the window is not the end.
        More fills can still arrive.
        """
        book = self.markets.get(slug)
        if book is None or book.closed:
            return
        if book.resolved or (ended and book.open_shares() <= SHARE and book.cost_basis() <= USDC):
            book.closed = True
            if not book.closed_ts:
                book.closed_ts = _time.time()


def _take(lot: Lot, qty: Decimal) -> tuple[Decimal, Decimal]:
    """Remove ``qty`` shares and the matching fraction of cost and fees."""
    cost, fee, _removed = _take_exact(lot, qty)
    return cost, fee


def _take_exact(lot: Lot, qty: Decimal) -> tuple[Decimal, Decimal, Decimal]:
    """Like ``_take`` but also returns the shares actually removed.

    The final take sweeps sub-share dust, so the removed quantity can exceed
    ``qty`` by up to one share quantum; the journal must record that exactly.
    """
    if lot.shares <= 0:
        return _ZERO, _ZERO, _ZERO
    before = lot.shares
    frac = qty / lot.shares
    cost = usdc(lot.cost * frac)
    fee = usdc(lot.fees * frac)
    # Last shares take the rounding remainder so the lot cannot keep dust cost.
    if lot.shares - qty <= SHARE:
        cost = lot.cost
        fee = lot.fees
        lot.shares = _ZERO
        lot.cost = _ZERO
        lot.fees = _ZERO
    else:
        lot.shares = shares_q(lot.shares - qty)
        lot.cost = usdc(lot.cost - cost)
        lot.fees = usdc(lot.fees - fee)
    return cost, fee, before - lot.shares


def _utc_day(now: datetime | None = None) -> str:
    ts = now or datetime.now(timezone.utc)
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts.astimezone(timezone.utc).strftime("%Y-%m-%d")
