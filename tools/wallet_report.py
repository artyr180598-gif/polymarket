"""Read-only strategy report for any public Polymarket wallet.

Uses only public Data API endpoints. Answers: how does this wallet trade
(maker vs taker, buy/sell, which markets, both sides, merge/redeem) and does
it earn (daily realized PnL on turnover over the last N days)?

    python tools/wallet_report.py 0xADDRESS [--days 7]
"""

from __future__ import annotations

import argparse
import collections
import json
import re
import sys
import time
import urllib.request

DATA = "https://data-api.polymarket.com"
HEADERS = {"User-Agent": "PolyBot/2 wallet-report"}


def get(url: str):
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=60) as response:
        return json.load(response)


def pages(url: str, limit_pages: int, stop=None) -> list[dict]:
    rows: list[dict] = []
    cursor = ""
    for _ in range(limit_pages):
        payload = get(url + (f"&cursor={cursor}" if cursor else ""))
        page = payload.get("data") or []
        rows += page
        if stop and stop(page):
            break
        pagination = payload.get("pagination") or {}
        if not pagination.get("has_more") or not pagination.get("next_cursor"):
            break
        cursor = pagination["next_cursor"]
    return rows


def family(slug: str) -> str:
    m = re.match(r"^([a-z]+)-updown-([0-9a-z]+)-\d+$", slug or "")
    return f"{m.group(1)} {m.group(2)}" if m else "other"


def start_ts(slug: str) -> int | None:
    m = re.match(r".*-updown-.*-(\d+)$", slug or "")
    return int(m.group(1)) if m else None


def report(address: str, days: int) -> dict:
    address = address.lower()
    now = time.time()
    trades = pages(f"{DATA}/v2/trades?user={address}&limit=500&taker_only=false", 4)
    taker = pages(f"{DATA}/v2/trades?user={address}&limit=500&taker_only=true", 4)
    t0 = min((r["timestamp"] for r in trades), default=now)
    taker = [r for r in taker if r["timestamp"] >= t0]
    usd = lambda rows: sum(float(r["size"]) * float(r["price"]) for r in rows)  # noqa: E731
    activity = pages(f"{DATA}/v2/activity?user={address}&limit=500", 4)
    fam = collections.Counter()
    for r in trades:
        fam[family(r.get("slug", ""))] += float(r["size"]) * float(r["price"])
    sides = collections.Counter(r.get("side") for r in trades)
    per_market = collections.defaultdict(set)
    for r in trades:
        per_market[r["slug"]].add(r.get("outcome"))
    two_sided = sum(1 for v in per_market.values() if len(v) > 1)

    cutoff = now - days * 86400

    def old_enough(page):
        stamps = [start_ts(r.get("slug", "")) for r in page]
        stamps = [s for s in stamps if s]
        return bool(stamps) and min(stamps) < cutoff - 86400

    closed = pages(
        f"{DATA}/v2/positions?user={address}&status=CLOSED&limit=1000&sort_by=TIMESTAMP&sort_direction=DESC",
        80, stop=old_enough,
    )
    daily = collections.defaultdict(lambda: [0.0, 0.0, 0])
    by_family = collections.defaultdict(lambda: [0.0, 0.0])
    for r in closed:
        ts = start_ts(r.get("slug", ""))
        if ts is None or ts < cutoff:
            continue
        cost = float(r.get("avg_price") or 0) * float(r.get("total_size") or 0)
        pnl = float(r.get("realized_pnl") or 0)
        day = time.strftime("%Y-%m-%d", time.gmtime(ts))
        daily[day][0] += pnl
        daily[day][1] += cost
        daily[day][2] += 1
        by_family[family(r["slug"])][0] += pnl
        by_family[family(r["slug"])][1] += cost
    total_pnl = sum(v[0] for v in daily.values())
    total_cost = sum(v[1] for v in daily.values())
    return {
        "address": address,
        "trade_window_h": round((max((r["timestamp"] for r in trades), default=now) - t0) / 3600, 1),
        "trades": len(trades),
        "trade_usd": round(usd(trades)),
        "taker_trades": len(taker),
        "taker_usd": round(usd(taker)),
        "maker_share_usd": round(1 - usd(taker) / usd(trades), 3) if trades else None,
        "sides": dict(sides),
        "markets": len(per_market),
        "two_sided_markets": two_sided,
        "families_usd": {k: round(v) for k, v in fam.most_common(8)},
        "activity_types": dict(collections.Counter(a.get("type") for a in activity)),
        "daily": {k: {"pnl": round(v[0]), "turnover": round(v[1]), "positions": v[2],
                      "edge_pct": round(100 * v[0] / v[1], 2) if v[1] else None}
                  for k, v in sorted(daily.items())},
        "total": {"pnl": round(total_pnl), "turnover": round(total_cost),
                  "edge_pct": round(100 * total_pnl / total_cost, 2) if total_cost else None},
        "by_family": {k: {"pnl": round(v[0]), "turnover": round(v[1]),
                          "edge_pct": round(100 * v[0] / v[1], 2) if v[1] else None}
                      for k, v in sorted(by_family.items(), key=lambda kv: -kv[1][1])[:10]},
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("address")
    parser.add_argument("--days", type=int, default=7)
    args = parser.parse_args()
    print(json.dumps(report(args.address, args.days), ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
