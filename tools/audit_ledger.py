"""Independent audit of a maker-strategy PAPER ledger from its raw trade tables.

Does not import the Portfolio code. From the ``fills``, ``merges`` and
``resolutions`` rows alone it recomputes cash, open shares per market and the
result of every closed market, then compares them with the saved snapshot.

    python tools/audit_ledger.py /data/polybot-maker.db

Exit code 0 = everything matches, 1 = a difference was found.
"""

from __future__ import annotations

import json
import sqlite3
import sys
from collections import defaultdict
from decimal import Decimal

TOL = Decimal("0.00001")


def D(value) -> Decimal:
    try:
        return Decimal(str(value))
    except Exception:  # noqa: BLE001
        return Decimal(0)


def audit(db_path: str, mode: str = "paper") -> dict:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    raw = conn.execute("SELECT v FROM kv WHERE k = ?", (f"portfolio:{mode}",)).fetchone()
    if raw is None:
        return {"ok": False, "problems": ["no portfolio snapshot"]}
    blob = json.loads(raw["v"])
    port = blob.get("portfolio", blob)
    problems: list[str] = []

    initial = D(port["initial_cash"])
    # Capital adjustments are journaled (CAPITAL); include them if present.
    capital = sum((D(json.loads(r["data"]).get("initial") or 0) for r in conn.execute(
        "SELECT data FROM journal WHERE mode = ? AND op = 'CAPITAL'", (mode,))), Decimal(0))
    opening = conn.execute(
        "SELECT data FROM journal WHERE mode = ? AND op = 'OPENING' ORDER BY seq DESC LIMIT 1", (mode,)
    ).fetchone()
    start_cash = D(json.loads(opening["data"])["cash"]) if opening else initial - capital
    opening_ts = float(json.loads(opening["data"]).get("ts") or 0) if opening else 0.0

    shares: dict[tuple[str, str], Decimal] = defaultdict(Decimal)
    cost: dict[str, Decimal] = defaultdict(Decimal)
    fees = Decimal(0)
    spent = Decimal(0)
    for row in conn.execute("SELECT * FROM fills WHERE mode = ? AND ts >= ? ORDER BY id", (mode, opening_ts)):
        n, px, fee = D(row["shares"]), D(row["price"]), D(row["fee"])
        notional = D(row["notional"])
        if abs(notional - n * px) > Decimal("0.000001"):
            problems.append(f"fill {row['id']}: notional {notional} ≠ {n}×{px}")
        shares[(row["slug"], row["outcome"])] += n
        cost[row["slug"]] += notional + fee
        fees += fee
        spent += notional + fee
    merged = Decimal(0)
    merge_pairs: dict[str, Decimal] = defaultdict(Decimal)
    for row in conn.execute("SELECT * FROM merges WHERE mode = ? AND ts >= ? ORDER BY id", (mode, opening_ts)):
        pairs = D(row["pairs"])
        merged += pairs
        merge_pairs[row["slug"]] += pairs
        for (slug, outcome) in list(shares):
            if slug == row["slug"]:
                shares[(slug, outcome)] -= pairs
    paid = Decimal(0)
    results = {}
    for row in conn.execute("SELECT * FROM resolutions WHERE mode = ? AND ts >= ?", (mode, opening_ts)):
        slug, winner, payout = row["slug"], row["winner"], D(row["payout"])
        held_winner = shares.get((slug, winner), Decimal(0))
        if winner not in ("FLAT", "MERGE") and abs(held_winner - payout) > TOL:
            problems.append(f"{slug}: payout {payout} ≠ remaining winning shares {held_winner}")
        paid += payout
        for key in [k for k in shares if k[0] == slug]:
            shares[key] = Decimal(0)
        expected = payout + merge_pairs.get(slug, Decimal(0)) - cost.get(slug, Decimal(0))
        if abs(expected - D(row["pnl"])) > TOL:
            problems.append(f"{slug}: recorded result {row['pnl']} ≠ payout+merges−cost {expected}")
        results[slug] = str(expected)

    cash_expected = start_cash + capital - spent + merged + paid
    cash_actual = D(port["cash"]) + D(port.get("reserved") or 0)
    if abs(cash_expected - cash_actual) > TOL:
        problems.append(f"cash: from trades {cash_expected} ≠ snapshot cash+reserved {cash_actual}")
    snap = {}
    for slug, book in (port.get("markets") or {}).items():
        for outcome, lot in (book.get("outcomes") or {}).items():
            if D(lot.get("shares")) > 0:
                snap[(slug, outcome)] = D(lot["shares"])
    for key in set(snap) | {k for k, v in shares.items() if abs(v) > TOL}:
        if abs(snap.get(key, Decimal(0)) - shares.get(key, Decimal(0))) > TOL:
            problems.append(f"position {key}: from trades {shares.get(key, 0)} ≠ snapshot {snap.get(key, 0)}")
    conn.close()
    return {
        "ok": not problems,
        "problems": problems,
        "fills_spent": str(spent),
        "merged_back": str(merged),
        "settled_paid": str(paid),
        "fees": str(fees),
        "cash_from_trades": str(cash_expected),
        "cash_snapshot": str(cash_actual),
        "closed_markets": len(results),
        "open_positions": {f"{k[0]}|{k[1]}": str(v) for k, v in snap.items()},
    }


def main() -> int:
    result = audit(sys.argv[1])
    print(json.dumps(result, ensure_ascii=False, indent=1))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
