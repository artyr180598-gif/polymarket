"""Real-time public order books from the Polymarket CLOB market WebSocket.

Read-only: subscribes to ``wss://ws-subscriptions-clob.polymarket.com/ws/market``
with token ids and keeps a local copy of each book. No credentials, no orders.

Message formats verified against the live feed on 2026-11-30:

* ``book``          — full snapshot: asset_id, timestamp (ms), bids, asks
* ``price_change``  — price_changes: [{asset_id, price, size, side, best_bid, best_ask}];
                      ``size`` is the new total at that price level (0 removes it),
                      ``side`` BUY = bid level, SELL = ask level
* ``last_trade_price`` — one event per match from the taker's side

Any malformed message is ignored; a stale or disconnected stream makes
``book()`` return None so the engine falls back to the HTTP /book endpoint.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import time
from collections import deque
from decimal import Decimal, InvalidOperation
from typing import Any

import aiohttp

log = logging.getLogger(__name__)

URL = "wss://ws-subscriptions-clob.polymarket.com/ws/market"


def _d(value: Any) -> Decimal | None:
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    return number if number.is_finite() else None


class LocalBook:
    __slots__ = ("bids", "asks", "server_ts", "updated_at")

    def __init__(self) -> None:
        self.bids: dict[Decimal, Decimal] = {}
        self.asks: dict[Decimal, Decimal] = {}
        self.server_ts = 0.0
        self.updated_at = 0.0

    def snapshot(self, bids: list, asks: list, server_ts: float, now: float) -> None:
        self.bids = {p: s for p, s in (_level(x) for x in bids) if p is not None and s and s > 0}
        self.asks = {p: s for p, s in (_level(x) for x in asks) if p is not None and s and s > 0}
        self.server_ts = server_ts
        self.updated_at = now

    def change(self, side: str, price: Decimal, size: Decimal, server_ts: float, now: float) -> None:
        levels = self.bids if side == "BUY" else self.asks
        if size <= 0:
            levels.pop(price, None)
        else:
            levels[price] = size
        self.server_ts = max(self.server_ts, server_ts)
        self.updated_at = now

    def as_api(self) -> tuple[list[dict], list[dict]]:
        """Same shape as the HTTP /book response (strings, unsorted is fine)."""
        bids = [{"price": str(p), "size": str(s)} for p, s in sorted(self.bids.items())]
        asks = [{"price": str(p), "size": str(s)} for p, s in sorted(self.asks.items(), reverse=True)]
        return bids, asks


def _level(item: Any) -> tuple[Decimal | None, Decimal | None]:
    if not isinstance(item, dict):
        return None, None
    return _d(item.get("price")), _d(item.get("size"))


class MarketStream:
    """One WebSocket connection; resubscribes when the wanted token set changes."""

    def __init__(self, *, stale_after_s: float = 30.0) -> None:
        self.books: dict[str, LocalBook] = {}
        self.trades: deque = deque(maxlen=5000)
        self.wanted: frozenset[str] = frozenset()
        self.subscribed: frozenset[str] = frozenset()
        self.connected = False
        self.last_message_at = 0.0
        self.connects = 0
        self.errors = 0
        self.messages = 0
        self.last_error = ""
        self.stale_after_s = float(stale_after_s)
        self._resubscribe = asyncio.Event()
        self._running = False

    # ---- public API ------------------------------------------------------

    def set_tokens(self, tokens: set[str]) -> None:
        wanted = frozenset(t for t in tokens if t)
        if wanted != self.wanted:
            self.wanted = wanted
            self._resubscribe.set()

    def healthy(self, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        return self.connected and bool(self.subscribed) and now - self.last_message_at <= self.stale_after_s

    def book(self, token: str, now: float | None = None) -> tuple[list[dict], list[dict]] | None:
        """Local book if the stream is live and has a snapshot for this token."""
        now = time.time() if now is None else now
        if not self.healthy(now) or token not in self.subscribed:
            return None
        local = self.books.get(token)
        if local is None or local.updated_at <= 0:
            return None
        return local.as_api()

    def status(self) -> dict[str, Any]:
        return {
            "connected": self.connected,
            "subscribed": len(self.subscribed),
            "books": sum(1 for b in self.books.values() if b.updated_at > 0),
            "last_message_age_s": round(time.time() - self.last_message_at, 1) if self.last_message_at else None,
            "connects": self.connects,
            "errors": self.errors,
            "messages": self.messages,
            "last_error": self.last_error,
        }

    # ---- message handling (pure, unit-tested) ------------------------------

    def apply(self, payload: Any, now: float | None = None) -> None:
        now = time.time() if now is None else now
        items = payload if isinstance(payload, list) else [payload]
        for item in items:
            if not isinstance(item, dict):
                continue
            self.messages += 1
            kind = item.get("event_type")
            server_ts = _ms(item.get("timestamp"))
            if kind == "book":
                token = str(item.get("asset_id") or "")
                if token:
                    self.books.setdefault(token, LocalBook()).snapshot(
                        item.get("bids") or [], item.get("asks") or [], server_ts, now)
            elif kind == "price_change":
                for change in item.get("price_changes") or []:
                    if not isinstance(change, dict):
                        continue
                    token = str(change.get("asset_id") or "")
                    price, size = _d(change.get("price")), _d(change.get("size"))
                    side = str(change.get("side") or "").upper()
                    local = self.books.get(token)
                    # A delta before the first snapshot cannot build a book.
                    if local is None or local.updated_at <= 0 or price is None or size is None:
                        continue
                    if side in ("BUY", "SELL"):
                        local.change(side, price, size, server_ts, now)
            elif kind == "last_trade_price":
                self.trades.append({
                    "token": str(item.get("asset_id") or ""), "price": item.get("price"),
                    "size": item.get("size"), "side": item.get("side"), "ts": server_ts,
                    "tx": item.get("transaction_hash"), "received_at": now,
                })

    # ---- connection loop ---------------------------------------------------

    async def run(self, session: aiohttp.ClientSession) -> None:
        self._running = True
        backoff = 1.0
        proxy = os.environ.get("WSS_PROXY") or os.environ.get("HTTPS_PROXY") or None
        while self._running:
            if not self.wanted:
                self.connected = False
                self._resubscribe.clear()
                try:
                    await asyncio.wait_for(self._resubscribe.wait(), timeout=5)
                except asyncio.TimeoutError:
                    pass
                continue
            tokens = self.wanted
            try:
                async with session.ws_connect(URL, heartbeat=10, proxy=proxy, timeout=15) as ws:
                    self._resubscribe.clear()
                    # Fresh snapshots arrive for the new token set; drop the rest.
                    self.books = {t: b for t, b in self.books.items() if t in tokens}
                    for book in self.books.values():
                        book.updated_at = 0.0
                    await ws.send_json({"assets_ids": sorted(tokens), "type": "market"})
                    self.subscribed = tokens
                    self.connected = True
                    self.connects += 1
                    backoff = 1.0
                    await self._read(ws)
            except asyncio.CancelledError:
                self.connected = False
                raise
            except Exception as exc:  # noqa: BLE001
                self.errors += 1
                self.last_error = f"{type(exc).__name__}: {exc}"[:200]
                log.warning("market websocket: %s", self.last_error)
            self.connected = False
            if self._running and not self._resubscribe.is_set():
                await asyncio.sleep(backoff * random.uniform(0.8, 1.2))
                backoff = min(30.0, backoff * 2)

    async def _read(self, ws) -> None:
        while self._running:
            receive = asyncio.ensure_future(ws.receive())
            change = asyncio.ensure_future(self._resubscribe.wait())
            done, _ = await asyncio.wait({receive, change}, timeout=30, return_when=asyncio.FIRST_COMPLETED)
            if change in done:
                receive.cancel()
                await ws.close()
                return
            change.cancel()
            if not done:
                receive.cancel()
                raise TimeoutError("no message for 30 s")
            message = receive.result()
            if message.type == aiohttp.WSMsgType.TEXT:
                self.last_message_at = time.time()
                if message.data in ("PONG", "pong"):
                    continue
                try:
                    self.apply(json.loads(message.data))
                except (ValueError, TypeError):
                    continue
            elif message.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.CLOSING, aiohttp.WSMsgType.ERROR):
                raise ConnectionError(f"websocket {message.type.name}")

    def stop(self) -> None:
        self._running = False
        self._resubscribe.set()


def _ms(value: Any) -> float:
    try:
        stamp = float(value)
    except (TypeError, ValueError):
        return 0.0
    return stamp / 1000.0 if stamp > 1e11 else stamp
