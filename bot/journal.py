"""Independent replay of the financial journal.

The portfolio snapshot in SQLite is what the bot runs on. The journal is an
append-only list of the exact deltas every portfolio operation applied,
committed in the same SQLite transaction as the snapshot. Replaying it from
the OPENING entry must reproduce the snapshot to the micro-dollar; any
difference means a mutation happened without a journal entry, an entry was
committed without its snapshot, or the snapshot was edited by hand.

This module does not import the Portfolio class on purpose: the replay must
not share code paths with the thing it audits.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Iterable

_ZERO = Decimal(0)
_TOL = Decimal("0.000001")


def _d(value: Any) -> Decimal:
    try:
        return Decimal(str(value))
    except Exception:  # noqa: BLE001
        return _ZERO


@dataclass
class JournalReplay:
    """Running totals rebuilt from journal entries only."""

    started: bool = False
    initial_cash: Decimal = _ZERO
    cash: Decimal = _ZERO
    reserved: Decimal = _ZERO
    realized: Decimal = _ZERO
    fees: Decimal = _ZERO
    gas: Decimal = _ZERO
    entries: int = 0
    # slug -> outcome -> [shares, cost, fees]
    lots: dict[str, dict[str, list[Decimal]]] = field(default_factory=dict)
    by_op: dict[str, int] = field(default_factory=dict)
    # slug -> realized result booked by journal entries (since the OPENING)
    realized_by_slug: dict[str, Decimal] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    seen_ids: set[str] = field(default_factory=set)
    # Statistics derived from the same entries (since the OPENING).
    realized_by_day: dict[str, Decimal] = field(default_factory=dict)
    realized_by_outcome: dict[str, Decimal] = field(default_factory=dict)
    fees_by_day: dict[str, Decimal] = field(default_factory=dict)
    opened_at: float = 0.0

    def apply(self, entry: dict) -> None:
        entry_id = str(entry.get("id") or "")
        if entry_id and entry_id in self.seen_ids:
            self.errors.append(f"запись журнала {entry_id[:12]} встречается дважды")
            return
        if entry_id:
            self.seen_ids.add(entry_id)
        op = str(entry.get("op") or "")
        self.entries += 1
        self.by_op[op] = self.by_op.get(op, 0) + 1
        if op == "OPENING":
            # A later OPENING (after a PAPER reset) restarts the replay.
            self.started = True
            self.initial_cash = _d(entry.get("initial_cash"))
            self.cash = _d(entry.get("cash"))
            self.reserved = _d(entry.get("reserved"))
            self.realized = _d(entry.get("realized"))
            self.fees = _d(entry.get("fees"))
            self.gas = _d(entry.get("gas"))
            self.lots = {
                slug: {name: [_d(v[0]), _d(v[1]), _d(v[2])] for name, v in (outcomes or {}).items()}
                for slug, outcomes in (entry.get("positions") or {}).items()
            }
            self.realized_by_slug = {}
            self.realized_by_day = {}
            self.realized_by_outcome = {}
            self.fees_by_day = {}
            self.opened_at = float(entry.get("ts") or 0)
            return
        if not self.started:
            self.errors.append(f"операция {op} до начальной записи OPENING")
            return
        self.initial_cash += _d(entry.get("initial"))
        self.cash += _d(entry.get("cash"))
        self.reserved += _d(entry.get("reserved"))
        realized = _d(entry.get("realized"))
        self.realized += realized
        self.fees += _d(entry.get("fees"))
        self.gas += _d(entry.get("gas"))
        slug = str(entry.get("slug") or "")
        if slug and realized:
            self.realized_by_slug[slug] = self.realized_by_slug.get(slug, _ZERO) + realized
        day = time.strftime("%Y-%m-%d", time.gmtime(float(entry.get("ts") or 0)))
        if realized:
            self.realized_by_day[day] = self.realized_by_day.get(day, _ZERO) + realized
        fee = _d(entry.get("fees"))
        if fee:
            self.fees_by_day[day] = self.fees_by_day.get(day, _ZERO) + fee
        self._attribute_outcome(op, entry, realized)
        for item in entry.get("lots") or []:
            try:
                name, d_shares, d_cost, d_fees = item
            except (TypeError, ValueError):
                self.errors.append(f"повреждённая запись лота в операции {op}")
                continue
            lot = self.lots.setdefault(slug, {}).setdefault(str(name), [_ZERO, _ZERO, _ZERO])
            lot[0] += _d(d_shares)
            lot[1] += _d(d_cost)
            lot[2] += _d(d_fees)
            if lot[0] < -_TOL or lot[1] < -_TOL or lot[2] < -_TOL:
                self.errors.append(f"журнал уводит лот {slug} {name} в минус")

    def _attribute_outcome(self, op: str, entry: dict, realized: Decimal) -> None:
        """Split realized PnL by outcome name (Up/Down/Yes/No) where it is well defined."""
        if not realized:
            return
        lots = entry.get("lots") or []
        if op in ("SELL", "REDEEM") and len(lots) == 1:
            name = str(lots[0][0])
            self.realized_by_outcome[name] = self.realized_by_outcome.get(name, _ZERO) + realized
        elif op == "SETTLE":
            winner = str(entry.get("winner") or "")
            for item in lots:
                name, d_shares, d_cost, d_fees = item
                payout = -_d(d_shares) if str(name) == winner else _ZERO
                pnl = payout + _d(d_cost) + _d(d_fees)
                self.realized_by_outcome[str(name)] = self.realized_by_outcome.get(str(name), _ZERO) + pnl
        else:
            key = "MERGE" if op == "MERGE" else op
            self.realized_by_outcome[key] = self.realized_by_outcome.get(key, _ZERO) + realized

    def extend(self, entries: Iterable[dict]) -> "JournalReplay":
        for entry in entries:
            self.apply(entry)
        return self

    def compare(self, portfolio) -> list[str]:
        """Differences between this replay and a live Portfolio object."""
        if not self.started:
            return ["журнал пуст: нет начальной записи OPENING"]
        problems = list(self.errors)
        # Locks are not journaled (they only move money between free cash and
        # the order reserve), so the replay checks their sum; the split is
        # checked by Portfolio.check_invariants (reserved == Σ locks).
        for name, ours, theirs in (
            ("стартовый капитал", self.initial_cash, portfolio.initial_cash),
            ("деньги (свободные + в заявках)", self.cash + self.reserved, portfolio.cash + portfolio.reserved),
            ("реализованный результат", self.realized, portfolio.realized),
            ("комиссии", self.fees, portfolio.fees_paid),
        ):
            if abs(ours - theirs) > _TOL:
                problems.append(f"{name}: журнал {ours} ≠ снапшот {theirs}")
        snapshot: dict[tuple[str, str], tuple[Decimal, Decimal, Decimal]] = {}
        for slug, book in portfolio.markets.items():
            for name, lot in book.outcomes.items():
                if lot.shares or lot.cost or lot.fees:
                    snapshot[(slug, name)] = (lot.shares, lot.cost, lot.fees)
        replayed: dict[tuple[str, str], tuple[Decimal, Decimal, Decimal]] = {}
        for slug, outcomes in self.lots.items():
            for name, (shares, cost, fees) in outcomes.items():
                if abs(shares) > _TOL or abs(cost) > _TOL or abs(fees) > _TOL:
                    replayed[(slug, name)] = (shares, cost, fees)
        for key in sorted(set(snapshot) | set(replayed)):
            a = replayed.get(key, (_ZERO, _ZERO, _ZERO))
            b = snapshot.get(key, (_ZERO, _ZERO, _ZERO))
            if any(abs(x - y) > _TOL for x, y in zip(a, b)):
                problems.append(
                    f"позиция {key[0]} {key[1]}: журнал {a[0]} шт/${a[1]} ≠ снапшот {b[0]} шт/${b[1]}"
                )
        return problems

    def summary(self) -> dict[str, Any]:
        return {
            "entries": self.entries,
            "by_op": dict(self.by_op),
            "cash": str(self.cash),
            "reserved": str(self.reserved),
            "realized": str(self.realized),
            "fees": str(self.fees),
            "errors": list(self.errors),
        }
