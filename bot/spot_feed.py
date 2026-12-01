"""Public BTC spot price for the fair-value model. Read-only, no credentials.

Primary: Binance market-data WebSocket ``btcusdt@trade`` on
``data-stream.binance.vision`` (the market-data-only host; stream.binance.com
refuses some regions). History is backfilled from 1-second klines on
``data-api.binance.vision`` at start and after every reconnect, so the
start-of-window average and the volatility are available immediately.
If the WebSocket keeps failing the feed polls the 1-second klines instead.

The feed never trades and holds no keys. A stale feed makes
``healthy()`` False and the engine stops opening new ladders.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import time
from typing import Any

import aiohttp

from .fair_value import SecondPrices

log = logging.getLogger(__name__)

WS_URLS = (
    "wss://data-stream.binance.vision/ws/btcusdt@trade",
    "wss://stream.binance.com:9443/ws/btcusdt@trade",
)
KLINES_URLS = (
    "https://data-api.binance.vision/api/v3/klines",
    "https://api.binance.com/api/v3/klines",
)


class SpotFeed:
    def __init__(self, *, symbol: str = "BTCUSDT", stale_after_s: float = 10.0, backfill_s: int = 900) -> None:
        self.symbol = symbol
        self.prices = SecondPrices(keep_s=1800)
        self.stale_after_s = float(stale_after_s)
        self.backfill_s = int(backfill_s)
        self.source = ""
        self.connected = False
        self.connects = 0
        self.errors = 0
        self.last_error = ""
        self.messages = 0
        self.last_trade_lag_ms: float | None = None
        self._running = False
        # Set when the price moved >= move_usd since the last signal; the
        # engine re-prices its bids at once instead of waiting for the timer.
        self.move_usd = 3.0
        self._signal_price = 0.0
        self._moved: asyncio.Event | None = None

    def moved_event(self) -> asyncio.Event:
        if self._moved is None:
            self._moved = asyncio.Event()
        return self._moved

    # ---- public --------------------------------------------------------------

    def healthy(self, now: float | None = None) -> bool:
        """Fresh prices: the newest second is at most ``stale_after_s`` old."""
        now = time.time() if now is None else now
        return self.prices.last_second > 0 and now - self.prices.last_second <= self.stale_after_s

    def status(self) -> dict[str, Any]:
        now = time.time()
        return {
            "healthy": self.healthy(now),
            "source": self.source,
            "connected": self.connected,
            "price": self.prices.last_price or None,
            "age_s": round(now - self.prices.last_second, 1) if self.prices.last_second else None,
            "lag_ms": self.last_trade_lag_ms,
            "seconds_held": len(self.prices.prices),
            "connects": self.connects,
            "errors": self.errors,
            "last_error": self.last_error,
        }

    def apply(self, payload: Any, now: float | None = None) -> None:
        """One Binance trade message (pure, unit-tested)."""
        now = time.time() if now is None else now
        if not isinstance(payload, dict) or payload.get("e") not in ("trade", "aggTrade"):
            return
        try:
            price = float(payload["p"])
            ts = float(payload["T"]) / 1000.0
        except (KeyError, TypeError, ValueError):
            return
        self.messages += 1
        self.last_trade_lag_ms = round((now - ts) * 1000.0, 1)
        self.prices.add(ts, price, now=now)
        if abs(price - self._signal_price) >= self.move_usd:
            self._signal_price = price
            if self._moved is not None:
                self._moved.set()

    def apply_klines(self, rows: Any, now: float | None = None) -> int:
        """Kline rows [openTime ms, o, h, l, close, ...]: close of second k at k.

        A live trade already recorded for a second wins over the kline of the
        same second only for the newest second (it may be more recent).
        """
        now = time.time() if now is None else now
        count = 0
        for row in rows or []:
            try:
                sec = int(row[0]) // 1000
                close = float(row[4])
            except (TypeError, ValueError, IndexError):
                continue
            if sec in self.prices.prices and sec >= self.prices.last_second:
                continue
            self.prices.add(sec, close, now=now)
            count += 1
        return count

    # ---- network ---------------------------------------------------------------

    async def _klines(self, session: aiohttp.ClientSession, start_ms: int, limit: int = 1000) -> list | None:
        proxy = os.environ.get("HTTPS_PROXY") or None
        for url in KLINES_URLS:
            try:
                async with session.get(
                    url, params={"symbol": self.symbol, "interval": "1s", "startTime": start_ms, "limit": limit},
                    proxy=proxy, timeout=aiohttp.ClientTimeout(total=10),
                ) as response:
                    if response.status == 200:
                        return await response.json()
                    self.last_error = f"klines HTTP {response.status}"
            except Exception as exc:  # noqa: BLE001
                self.last_error = f"klines {type(exc).__name__}: {exc}"[:200]
        self.errors += 1
        return None

    async def backfill(self, session: aiohttp.ClientSession, seconds: int | None = None) -> int:
        seconds = self.backfill_s if seconds is None else seconds
        start = int(time.time()) - seconds
        got = 0
        while start < int(time.time()) - 1:
            rows = await self._klines(session, start * 1000)
            if not rows:
                break
            got += self.apply_klines(rows)
            last = int(rows[-1][0]) // 1000
            if last <= start:
                break
            start = last + 1
            if len(rows) < 1000:
                break
        return got

    async def run(self, session: aiohttp.ClientSession) -> None:
        self._running = True
        proxy = os.environ.get("WSS_PROXY") or os.environ.get("HTTPS_PROXY") or None
        backoff = 1.0
        failures = 0
        while self._running:
            gap = int(time.time()) - self.prices.last_second if self.prices.last_second else self.backfill_s
            await self.backfill(session, min(self.backfill_s, max(gap + 5, 30)))
            connected_once = False
            for url in WS_URLS:
                try:
                    async with session.ws_connect(url, heartbeat=15, proxy=proxy, timeout=15) as ws:
                        self.connected = True
                        connected_once = True
                        self.connects += 1
                        self.source = "binance-ws"
                        backoff = 1.0
                        failures = 0
                        # Fill the seconds missed while connecting.
                        await self.backfill(session, 20)
                        # Official 1-second closes replace live values every
                        # 30 s (same source the model was validated on).
                        refresher = asyncio.ensure_future(self._refresh(session))
                        try:
                            await self._read(ws)
                        finally:
                            refresher.cancel()
                except asyncio.CancelledError:
                    self.connected = False
                    raise
                except Exception as exc:  # noqa: BLE001
                    self.errors += 1
                    self.last_error = f"{type(exc).__name__}: {exc}"[:200]
                    log.warning("spot feed %s: %s", url, self.last_error)
                self.connected = False
                if connected_once or not self._running:
                    break
            if not self._running:
                break
            if not connected_once:
                failures += 1
                if failures >= 2:
                    # Fallback: poll 1-second klines until the socket works again.
                    self.source = "binance-rest"
                    until = time.time() + 60
                    while self._running and time.time() < until:
                        await self.backfill(session, 10)
                        await asyncio.sleep(1.0)
                    continue
            await asyncio.sleep(backoff * random.uniform(0.8, 1.2))
            backoff = min(30.0, backoff * 2)

    async def _refresh(self, session: aiohttp.ClientSession) -> None:
        while self._running:
            await asyncio.sleep(30)
            try:
                await self.backfill(session, 70)
            except Exception as exc:  # noqa: BLE001
                self.last_error = f"refresh {type(exc).__name__}: {exc}"[:200]

    async def _read(self, ws) -> None:
        while self._running:
            message = await ws.receive(timeout=20)
            if message.type == aiohttp.WSMsgType.TEXT:
                try:
                    self.apply(json.loads(message.data))
                except (ValueError, TypeError):
                    continue
            elif message.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.CLOSING, aiohttp.WSMsgType.ERROR):
                raise ConnectionError(f"websocket {message.type.name}")

    def stop(self) -> None:
        self._running = False
