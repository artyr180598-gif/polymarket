"""Fair probability of "Up" for Polymarket BTC up/down windows.

Resolution rule (market description, checked on 20 closed markets on
2026-12-01): "Up" wins when the Chainlink BTC/USD 60-second TWAP at the end
of the window is >= the same TWAP at its start (``priceToBeat`` equals the
previous window's ``finalPrice``). A plain open/close spot comparison gives
the other answer in about 1 window in 10.

The bot cannot read Chainlink without credentials, so it rebuilds both
averages from public Binance BTCUSDT one-second prices. Over 877 BTC 5m
windows (2026-11-28..12-01) the average over seconds [t-65, t-5) of the
Binance 1s closes reproduced the official result in 98.7% of windows, with a
$1.9 error on the start-to-end move. A constant Binance/Chainlink basis
cancels because both averages come from the same feed.

Between now and the end of the window the price is modelled as a driftless
random walk with the volatility of the last 10 minutes. Seconds of the final
average that have already happened are known exactly. Over the same 72 h the
model was calibrated (e.g. 0.5–0.6 → 60.8% Up, 0.9–1.0 → 98.1% Up).

Pure functions, no network.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

# Validated on BTC 5-minute windows (877 markets) with the BTCUSDT feed.
# Other assets need their own feed; other timeframes may resolve by other
# rules and need more history than the feed keeps (30 min).
SUPPORTED = {("BTC", "5m")}

TWAP_SECONDS = 60
TWAP_LAG = 5
SIGMA_LOOKBACK = 600
# How long a resting bid can be stale after BTC moves: feed + loop + cancel.
REACTION_S = 2.0


def model_supports(asset: str, timeframe: str) -> bool:
    return (str(asset).upper(), str(timeframe).lower()) in SUPPORTED


class SecondPrices:
    """Last price per UTC second, carried forward over quiet seconds."""

    def __init__(self, keep_s: int = 1800) -> None:
        self.keep_s = int(keep_s)
        self.prices: dict[int, float] = {}
        self.last_second = 0
        self.last_price = 0.0
        self.updated_at = 0.0

    def add(self, ts: float, price: float, now: float | None = None) -> None:
        if not (price > 0 and math.isfinite(price)):
            return
        sec = int(ts)
        if self.last_second and self.last_second < sec - 1 and sec - self.last_second <= 120:
            # Quiet seconds without a trade keep the previous price, exactly
            # like a Binance 1-second kline (close = previous close). Without
            # this a calm market looked like a data gap and the model refused
            # to price whole windows.
            for gap in range(self.last_second + 1, sec):
                self.prices.setdefault(gap, self.last_price)
        self.prices[sec] = float(price)
        if sec >= self.last_second:
            self.last_second = sec
            self.last_price = float(price)
        self.updated_at = ts if now is None else now
        if len(self.prices) > self.keep_s + 120:
            cutoff = self.last_second - self.keep_s
            for key in [k for k in self.prices if k < cutoff]:
                del self.prices[key]

    def at(self, sec: int, max_carry: int = 30) -> float | None:
        """Price at the close of ``sec``: the last print at or before it."""
        for back in range(max_carry + 1):
            value = self.prices.get(sec - back)
            if value is not None:
                return value
        return None

    def coverage(self, start: int, end: int) -> float:
        if end <= start:
            return 0.0
        return sum(1 for s in range(start, end) if s in self.prices) / (end - start)


def _var_sum(first_offset: int, count: int) -> float:
    """Var(Σ_{i<count} B(first_offset + i)) / σ² for a unit random walk B."""
    return float(sum((first_offset + i) * (2 * (count - i) - 1) for i in range(count)))


def _phi(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


@dataclass(frozen=True)
class FairQuote:
    p_up: float
    start_avg: float
    expected_end_avg: float
    sd: float
    sigma_1s: float
    spot: float
    # Typical change of p_up over REACTION_S seconds (one-sigma BTC move).
    # Fast markets get a wider safety margin: a bid that is fair now can be
    # stale before it is cancelled, and that is exactly when sellers hit it.
    move: float = 0.0


def sigma_per_second(prices: SecondPrices, now_sec: int, lookback: int = SIGMA_LOOKBACK) -> float | None:
    diffs = []
    prev = prices.at(now_sec - lookback - 1)
    for sec in range(now_sec - lookback, now_sec):
        cur = prices.at(sec)
        if cur is not None and prev is not None:
            diffs.append(cur - prev)
        prev = cur
    if len(diffs) < lookback * 0.5:
        return None
    return math.sqrt(sum(d * d for d in diffs) / len(diffs))


def window_avg(prices: SecondPrices, end_sec: int) -> float | None:
    """The settlement average that closes at ``end_sec`` (seconds [end-65, end-5))."""
    lo, hi = end_sec - TWAP_SECONDS - TWAP_LAG, end_sec - TWAP_LAG
    if prices.coverage(lo, hi) < 0.8:
        return None
    vals = [prices.at(s) for s in range(lo, hi)]
    vals = [v for v in vals if v is not None]
    return sum(vals) / len(vals) if vals else None


def fair_up(prices: SecondPrices, start_ts: float, end_ts: float, now: float) -> FairQuote | None:
    """P(Up) for the window [start_ts, end_ts) using prices known at ``now``.

    None when the start average or the volatility cannot be computed (the
    feed was not running at the start of the window, or has a long gap).
    """
    start, end = int(start_ts), int(end_ts)
    now_sec = int(now)  # seconds < now_sec are complete
    if now_sec <= start - TWAP_LAG:
        return None
    start_avg = window_avg(prices, start)
    if start_avg is None:
        return None
    sigma = sigma_per_second(prices, now_sec)
    if sigma is None or sigma <= 0:
        return None
    spot = prices.at(now_sec - 1, max_carry=10)
    if spot is None:
        return None
    lo, hi = end - TWAP_SECONDS - TWAP_LAG, end - TWAP_LAG
    known = [prices.at(s) for s in range(lo, min(hi, now_sec))]
    known = [v for v in known if v is not None]
    unknown = max(0, hi - max(lo, now_sec))
    if len(known) + unknown < TWAP_SECONDS * 0.8:
        return None
    total = len(known) + unknown
    mean = (sum(known) + unknown * spot) / total
    first = max(lo, now_sec) - (now_sec - 1)
    sd = math.sqrt(_var_sum(first, unknown)) * sigma / total if unknown else 0.0
    if sd <= 1e-12:
        p = 1.0 if mean >= start_avg else 0.0
        move = 0.0
    else:
        z = (mean - start_avg) / sd
        p = _phi(z)
        density = math.exp(-0.5 * z * z) / math.sqrt(2.0 * math.pi)
        move = min(0.5, density * (unknown / total) * sigma * math.sqrt(REACTION_S) / sd)
    return FairQuote(p_up=p, start_avg=start_avg, expected_end_avg=mean, sd=sd, sigma_1s=sigma, spot=spot,
                     move=move)
