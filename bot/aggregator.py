"""Aggregation of compatible below-minimum source fills.

A source fill whose scaled size is below the market's minimum order cannot be
copied alone. Instead of dropping it, it joins a bucket of compatible fills:

* same token (market + outcome) and same side;
* same size mode;
* price within ``band`` of the bucket's first price;
* inside a bounded time window and member count.

When the bucket's combined target reaches the minimum, ONE order is simulated
and its result is split back to every source event in proportion to that
event's own target. Every member keeps its event id, its share of the shares,
cost and fee, and gets its own ledger row. Nothing is attributed to a random
member and rounding remainders go to the last member so totals are exact.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from decimal import Decimal, ROUND_DOWN

from .accounting import D, usdc

_ZERO = Decimal(0)
SHARE_Q = Decimal("0.000001")


@dataclass
class AggMember:
    event_id: str
    tx: str
    trade_ts: float
    detected_at: float
    wallet_size: Decimal
    wallet_price: Decimal
    scale: Decimal
    target: Decimal  # wallet_size × scale, unfloored
    job: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "event_id": self.event_id, "tx": self.tx, "trade_ts": self.trade_ts,
            "detected_at": self.detected_at, "wallet_size": str(self.wallet_size),
            "wallet_price": str(self.wallet_price), "scale": str(self.scale),
            "target": str(self.target), "job": dict(self.job),
        }

    @classmethod
    def from_dict(cls, raw: dict) -> "AggMember":
        return cls(
            event_id=str(raw["event_id"]), tx=str(raw.get("tx") or ""),
            trade_ts=float(raw.get("trade_ts") or 0), detected_at=float(raw.get("detected_at") or 0),
            wallet_size=D(raw.get("wallet_size") or 0), wallet_price=D(raw.get("wallet_price") or 0),
            scale=D(raw.get("scale") or 0), target=D(raw.get("target") or 0),
            job=dict(raw.get("job") or {}),
        )


@dataclass
class AggBucket:
    batch_id: str
    token_id: str
    slug: str
    outcome: str
    side: str
    condition_id: str
    mode: str
    anchor_price: Decimal
    opened_at: float
    members: list[AggMember] = field(default_factory=list)
    attempts: int = 0

    @property
    def key(self) -> str:
        return f"{self.token_id}|{self.side}|{self.mode}"

    def total(self) -> Decimal:
        return sum((m.target for m in self.members), _ZERO)

    def compatible(self, price: Decimal, band: Decimal) -> bool:
        return abs(D(price) - self.anchor_price) <= D(band)

    def limit_reference(self) -> Decimal:
        """Price every member would accept: the lowest for BUY, highest for SELL."""
        prices = [m.wallet_price for m in self.members]
        return min(prices) if self.side == "BUY" else max(prices)

    def oldest_ts(self) -> float:
        return min((m.trade_ts or m.detected_at for m in self.members), default=self.opened_at)

    def to_dict(self) -> dict:
        return {
            "batch_id": self.batch_id, "token_id": self.token_id, "slug": self.slug,
            "outcome": self.outcome, "side": self.side, "condition_id": self.condition_id,
            "mode": self.mode, "anchor_price": str(self.anchor_price), "opened_at": self.opened_at,
            "attempts": self.attempts, "members": [m.to_dict() for m in self.members],
        }

    @classmethod
    def from_dict(cls, raw: dict) -> "AggBucket":
        return cls(
            batch_id=str(raw["batch_id"]), token_id=str(raw.get("token_id") or ""),
            slug=str(raw.get("slug") or ""), outcome=str(raw.get("outcome") or ""),
            side=str(raw.get("side") or ""), condition_id=str(raw.get("condition_id") or ""),
            mode=str(raw.get("mode") or ""), anchor_price=D(raw.get("anchor_price") or 0),
            opened_at=float(raw.get("opened_at") or 0), attempts=int(raw.get("attempts") or 0),
            members=[AggMember.from_dict(m) for m in raw.get("members") or []],
        )


class Aggregator:
    """In-memory buckets; the engine persists ``to_list()`` atomically."""

    def __init__(self, buckets: list[AggBucket] | None = None) -> None:
        self.buckets: list[AggBucket] = list(buckets or [])

    def find(self, token_id: str, side: str, mode: str, price: Decimal, band: Decimal,
             max_events: int) -> AggBucket | None:
        for bucket in self.buckets:
            if (bucket.token_id == token_id and bucket.side == side and bucket.mode == mode
                    and bucket.compatible(price, band) and len(bucket.members) < max_events):
                return bucket
        return None

    def add(self, *, job, scale: Decimal, mode: str, band: Decimal, max_events: int,
            now: float) -> AggBucket:
        target = D(job.wallet_size) * D(scale)
        member = AggMember(
            event_id=job.event_id, tx=job.tx, trade_ts=job.trade_ts, detected_at=job.detected_at,
            wallet_size=D(job.wallet_size), wallet_price=D(job.wallet_price), scale=D(scale),
            target=target, job=job.to_dict(),
        )
        bucket = self.find(job.token_id, job.side, mode, job.wallet_price, band, max_events)
        if bucket is None:
            bucket = AggBucket(
                batch_id="agg-" + uuid.uuid4().hex[:16], token_id=job.token_id, slug=job.slug,
                outcome=job.outcome, side=job.side, condition_id=job.condition_id, mode=mode,
                anchor_price=D(job.wallet_price), opened_at=float(now),
            )
            self.buckets.append(bucket)
        if any(m.event_id == member.event_id for m in bucket.members):
            return bucket  # idempotent: an event joins a bucket once
        bucket.members.append(member)
        return bucket

    def remove(self, bucket: AggBucket) -> None:
        self.buckets = [b for b in self.buckets if b.batch_id != bucket.batch_id]

    def holds(self, event_id: str) -> bool:
        return any(m.event_id == event_id for b in self.buckets for m in b.members)

    def conflicting(self, *, token_id: str, slug: str, kind: str, side: str) -> list[AggBucket]:
        """Buckets an incoming event must settle first to keep wallet order."""
        out = []
        for bucket in self.buckets:
            if kind in ("MERGE", "REDEEM", "SPLIT"):
                if bucket.slug == slug:
                    out.append(bucket)
            elif bucket.token_id == token_id and bucket.side != side:
                out.append(bucket)
        return out

    def to_list(self) -> list[dict]:
        return [b.to_dict() for b in self.buckets]

    @classmethod
    def from_list(cls, raw: list | None) -> "Aggregator":
        buckets = []
        for item in raw or []:
            try:
                buckets.append(AggBucket.from_dict(item))
            except (KeyError, TypeError, ValueError, ArithmeticError):
                continue
        return cls(buckets)


def allocate(targets: list[Decimal], shares: Decimal, cost: Decimal, fee: Decimal) -> list[tuple[Decimal, Decimal, Decimal]]:
    """Split one execution across members pro rata to their targets.

    Returns (shares, cost, fee) per member. Each column sums exactly to the
    executed total; shares are floored to 1e-6 and the remainder of every
    column goes to the last member.
    """
    if not targets:
        return []
    total = sum(targets, _ZERO)
    if total <= 0 or shares <= 0:
        return [(_ZERO, _ZERO, _ZERO) for _ in targets]
    out: list[tuple[Decimal, Decimal, Decimal]] = []
    used_s = used_c = used_f = _ZERO
    for index, target in enumerate(targets):
        if index == len(targets) - 1:
            out.append((shares - used_s, usdc(cost - used_c), usdc(fee - used_f)))
            break
        part_s = (shares * target / total).quantize(SHARE_Q, rounding=ROUND_DOWN)
        # Round the parts down so the last member's remainder is never negative.
        part_c = (cost * part_s / shares).quantize(SHARE_Q, rounding=ROUND_DOWN)
        part_f = (fee * part_s / shares).quantize(SHARE_Q, rounding=ROUND_DOWN)
        out.append((part_s, part_c, part_f))
        used_s += part_s
        used_c += part_c
        used_f += part_f
    return out
