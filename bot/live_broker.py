"""Real-money order execution for the maker strategy (OFF by default).

Same interface as ``execution.PaperBroker`` so the strategy, the limits and the
accounting are the exact code the paper accounts run:

* ``place()`` locks the collateral locally and queues a post-only limit BUY;
  a background worker submits it to the CLOB through the official
  ``polymarket-client`` SDK. A rejection releases the lock.
* ``cancel()`` moves the order to ``ghosts`` (it may still fill until the
  exchange confirms the cancel) and queues the cancel. When the exchange
  reports the final state the last fill is emitted and the rest of the lock
  is released.
* Fills come from the exchange itself (``size_matched`` of our own orders),
  not from the public tape. ``drain_fills()`` hands them to the engine.
* A heartbeat is sent every 5 s; if the bot stops (crash, hang, lost
  network) the exchange cancels all its orders by itself after ~10 s.

The client is injected, so tests run against a fake exchange and the SDK
is imported only by ``create_owner_client``. The account is a dedicated
trading account holding only the money meant for the bot.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from dataclasses import dataclass, field
from decimal import ROUND_DOWN, Decimal
from typing import Any

from .accounting import D, Portfolio
from .execution import Fill, Resting

log = logging.getLogger(__name__)

_ZERO = Decimal(0)
_UNITS = Decimal(10) ** 6  # pUSD and CTF shares use 6 decimals
_OPEN_STATUSES = {"LIVE", "OPEN", "DELAYED", "UNMATCHED", "PENDING"}


# Polygon JSON-RPC endpoints tried in order when the SDK default is refused
# (polygon.drpc.org answered Railway with a Cloudflare 400 on 03.12).
RPC_FALLBACKS = (
    "https://polygon-bor-rpc.publicnode.com",
    "https://polygon.llamarpc.com",
    "https://polygon-rpc.com",
    "https://1rpc.io/matic",
    "https://polygon.drpc.org",
)


def production_environment(rpc_url: str | None = None) -> Any:
    """The SDK's production environment, optionally with another Polygon RPC."""
    import dataclasses  # noqa: PLC0415

    from polymarket import environments  # noqa: PLC0415

    base = environments.PRODUCTION
    if not rpc_url:
        return base
    config = dataclasses.replace(base._config, rpc_url=rpc_url)  # noqa: SLF001
    return environments._create_environment(name=base.name, config=config)  # noqa: SLF001


async def pick_rpc(session: Any, candidates: list[str], timeout_s: float = 6.0) -> str | None:
    """First endpoint that answers eth_chainId with Polygon mainnet (137)."""
    import aiohttp  # noqa: PLC0415

    body = {"jsonrpc": "2.0", "id": 1, "method": "eth_chainId", "params": []}
    for url in candidates:
        if not url:
            continue
        try:
            async with session.post(url, json=body, timeout=aiohttp.ClientTimeout(total=timeout_s)) as r:
                if r.status != 200:
                    continue
                data = await r.json(content_type=None)
                if str(data.get("result", "")).lower() == "0x89":
                    return url
        except Exception:  # noqa: BLE001
            continue
    return None


async def create_owner_client(*, private_key: str, deposit_wallet: str, relayer_api_key: str,
                              relayer_address: str, rpc_url: str | None = None) -> Any:
    """SDK client for the dedicated trading account (owner signer + Relayer key).

    Merge and redeem are wallet transactions that only the owner signer can
    submit through the Relayer, so a trading-only Session Key is not enough
    for this strategy. Imported lazily: the paper bot never loads a signer.
    """
    from polymarket import AsyncSecureClient, RelayerApiKey  # noqa: PLC0415

    return await AsyncSecureClient.create(
        private_key=private_key, wallet=deposit_wallet,
        api_key=RelayerApiKey(key=relayer_api_key, address=relayer_address),
        environment=production_environment(rpc_url),
    )


@dataclass
class _Live:
    """Exchange-side state of one local order."""

    exchange_id: str = ""
    matched: Decimal = _ZERO       # size_matched already turned into fills
    submitted: bool = False
    cancel_wanted: bool = False
    cancel_sent: bool = False
    final: bool = False
    condition_id: str = ""


@dataclass
class LiveBroker:
    portfolio: Portfolio
    client: Any = None
    orders: dict[str, Resting] = field(default_factory=dict)
    ghosts: dict[str, Resting] = field(default_factory=dict)
    # Interface parity with PaperBroker (not used for real orders).
    trade_through: bool = False
    latency_s: float = 0.0
    placed_count: int = 0
    cancel_count: int = 0
    rejected_count: int = 0
    poll_s: float = 1.0
    heartbeat_s: float = 5.0
    state: dict[str, _Live] = field(default_factory=dict)
    fills: list[Fill] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    last_heartbeat_ok: float = 0.0
    last_poll_ok: float = 0.0
    unknown_cancelled: int = 0
    unknown_filled: list[str] = field(default_factory=list)
    _actions: list[tuple[str, str]] = field(default_factory=list)
    _heartbeat_id: str = ""
    _running: bool = False
    _done_tokens: dict[str, str] = field(default_factory=dict)
    _release_after_fills: set[str] = field(default_factory=set)
    # Order whose placement request is on the wire right now: an emergency
    # stop must not forget it, or an accepted order would rest untracked.
    _inflight: str = ""
    last_fill_at: float = 0.0

    # ---- synchronous interface used by the engine ------------------------

    def place(
        self,
        *,
        outcome: str,
        token_id: str,
        price: Decimal,
        shares: Decimal,
        best_ask: Decimal | None,
        bid_size_at_price: Decimal,
        condition_id: str = "",
    ) -> str | None:
        price = D(price)
        # CLOB precision: shares to 2 decimals (rounded down), price on tick.
        shares = D(shares).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
        if shares <= 0 or price <= 0 or price >= 1:
            return None
        if best_ask is not None and price >= D(best_ask):
            return None  # post-only would be rejected; never cross the ask
        notional = price * shares
        order_id = "L" + uuid.uuid4().hex[:11]
        if not self.portfolio.lock(order_id, notional):
            return None
        self.orders[order_id] = Resting(
            order_id=order_id, outcome=outcome, token_id=token_id, price=price,
            remaining=shares, original=shares, queue_ahead=D(bid_size_at_price),
            placed_at=time.time(), queue_at_placement=D(bid_size_at_price),
        )
        self.state[order_id] = _Live(condition_id=condition_id)
        self._actions.append(("place", order_id))
        self.placed_count += 1
        return order_id

    def cancel(self, order_id: str) -> None:
        order = self.orders.pop(order_id, None)
        if order is None:
            return
        order.cancel_ts = time.time()
        self.ghosts[order_id] = order
        st = self.state.setdefault(order_id, _Live())
        st.cancel_wanted = True
        self._actions.append(("cancel", order_id))
        self.cancel_count += 1

    def cancel_all(self) -> None:
        for order_id in list(self.orders):
            self.cancel(order_id)

    def open_orders(self) -> list[Resting]:
        return list(self.orders.values())

    def observe_level(self, order_id: str, level_size: Decimal, now: float, grace_s: float) -> None:
        """Real queue position is the exchange's business; nothing to model."""

    def on_trade(self, *args, **kwargs) -> list[Fill]:  # noqa: ARG002
        """Public prints never fill a real order; the exchange reports fills."""
        return []

    def release_expired_ghosts(self, *args, **kwargs) -> list[str]:  # noqa: ARG002
        """Ghosts are released when the exchange confirms their final state."""
        return []

    def drain_fills(self, token_ids: set[str] | None = None) -> list[Fill]:
        keep, out = [], []
        for fill in self.fills:
            token = self._token_of(fill.order_id)
            (out if token_ids is None or token in token_ids else keep).append(fill)
        self.fills = keep
        return out

    def _token_of(self, order_id: str) -> str:
        order = self.orders.get(order_id) or self.ghosts.get(order_id)
        if order is not None:
            return order.token_id
        return self._done_tokens.get(order_id, "")

    # ---- exchange side ---------------------------------------------------

    async def process_actions(self) -> None:
        """Submit queued placements and cancels in order (one at a time)."""
        while self._actions:
            kind, order_id = self._actions.pop(0)
            try:
                if kind == "place":
                    await self._submit(order_id)
                else:
                    await self._send_cancel(order_id)
            except Exception as exc:  # noqa: BLE001
                self._error(f"{kind} {order_id}: {type(exc).__name__}: {exc}")
                if kind == "place":
                    st = self.state.get(order_id)
                    if st is not None and not st.submitted:
                        # Unknown whether the exchange took it. Never re-send
                        # blindly: drop it locally; if it did reach the book,
                        # poll() finds an order we do not know and cancels it.
                        self.orders.pop(order_id, None)
                        self.ghosts.pop(order_id, None)
                        self.portfolio.unlock(order_id)
                        st.final = True

    async def _submit(self, order_id: str) -> None:
        order = self.orders.get(order_id) or self.ghosts.get(order_id)
        st = self.state.get(order_id)
        if order is None or st is None or st.submitted:
            return
        if st.cancel_wanted and order_id in self.ghosts:
            # Cancelled before it ever left: nothing to send, release at once.
            self._finalize(order_id)
            return
        self._inflight = order_id
        try:
            response = await self.client.place_limit_order(
                token_id=order.token_id, price=str(order.price), size=str(order.original),
                side="BUY", post_only=True,
            )
        finally:
            self._inflight = ""
        if not getattr(response, "ok", False):
            self.rejected_count += 1
            self._error(f"заявка отклонена биржей: {getattr(response, 'code', '')} {getattr(response, 'message', '')}")
            self.orders.pop(order_id, None)
            self.ghosts.pop(order_id, None)
            self.portfolio.unlock(order_id)
            st.final = True
            return
        st.exchange_id = str(response.order_id)
        st.submitted = True
        if st.cancel_wanted:
            await self._send_cancel(order_id)

    async def _send_cancel(self, order_id: str) -> None:
        st = self.state.get(order_id)
        if st is None or st.final:
            return
        if not st.submitted:
            if order_id not in self.orders and order_id in self.ghosts and not any(
                a == ("place", order_id) for a in self._actions
            ):
                self._finalize(order_id)
            return  # _submit sends the cancel right after acceptance
        if not st.cancel_sent:
            await self.client.cancel_order(order_id=st.exchange_id)
            st.cancel_sent = True
        await self._refresh(order_id)

    async def poll(self) -> None:
        """Turn exchange-reported matched size into fills; finish cancelled orders."""
        tracked = [oid for oid, st in self.state.items() if st.submitted and not st.final]
        open_by_id: dict[str, Any] = {}
        async for item in self.client.list_open_orders().iter_items():
            open_by_id[str(item.id)] = item
        known = {st.exchange_id for st in self.state.values() if st.exchange_id}
        for exchange_id in open_by_id:
            if exchange_id not in known:
                # An order this bot does not track (lost response, earlier
                # run): it must not keep resting with our money.
                await self.client.cancel_order(order_id=exchange_id)
                self.unknown_cancelled += 1
                row = open_by_id[exchange_id]
                matched = D(getattr(row, "size_matched", 0) or 0)
                if matched > 0:
                    # Money the books do not show was spent: the balance check
                    # stops trading; this line says why.
                    self.unknown_filled.append(f"{matched} шт по {getattr(row, 'price', '?')}")
                    self._error(f"на бирже исполнилась заявка, которой нет в учёте: {matched} шт "
                                f"по {getattr(row, 'price', '?')} — снята, учёт остановит торговлю")
                else:
                    self._error(f"снята неизвестная заявка {exchange_id[:12]}")
        for order_id in tracked:
            st = self.state[order_id]
            row = open_by_id.get(st.exchange_id)
            if row is not None:
                self._absorb(order_id, D(row.size_matched))
            else:
                await self._refresh(order_id)
        self.last_poll_ok = time.time()

    async def _refresh(self, order_id: str) -> None:
        st = self.state.get(order_id)
        if st is None or not st.exchange_id or st.final:
            return
        row = await self.client.get_order(order_id=st.exchange_id)
        self._absorb(order_id, D(row.size_matched))
        status = str(getattr(row, "status", "")).upper()
        filled = D(row.size_matched) >= D(row.original_size)
        if filled or status not in _OPEN_STATUSES:
            self._finalize(order_id)

    def _absorb(self, order_id: str, matched_now: Decimal) -> None:
        st = self.state[order_id]
        delta = matched_now - st.matched
        if delta <= 0:
            return
        order = self.orders.get(order_id) or self.ghosts.get(order_id)
        if order is None:
            return
        delta = min(delta, order.remaining)
        st.matched += delta
        order.remaining -= delta
        self.last_fill_at = time.time()
        self.fills.append(Fill(
            order_id=order_id, outcome=order.outcome, shares=delta, price=order.price,
            fee=_ZERO, role="MAKER", placed_at=order.placed_at, book="exchange",
            trade_ts=time.time(),
        ))
        if order.remaining <= Decimal("0.0000005"):
            self._done_tokens[order_id] = order.token_id
            self.orders.pop(order_id, None)
            self.ghosts.pop(order_id, None)
            st.final = True

    def _finalize(self, order_id: str) -> None:
        order = self.orders.pop(order_id, None) or self.ghosts.pop(order_id, None)
        st = self.state.get(order_id)
        if st is not None:
            st.final = True
        if order is not None:
            self._done_tokens[order_id] = order.token_id
        # Fills already emitted spent their part of the lock in buy_fill; the
        # engine applies queued fills before this release matters, and unlock
        # only returns what is still locked.
        if not any(f.order_id == order_id for f in self.fills):
            self.portfolio.unlock(order_id)
        else:
            self._release_after_fills.add(order_id)

    def release_after_fills(self) -> None:
        """Release locks of finished orders once their last fills were booked."""
        pending = {f.order_id for f in self.fills}
        for order_id in list(self._release_after_fills):
            if order_id not in pending:
                self.portfolio.unlock(order_id)
                self._release_after_fills.discard(order_id)

    async def heartbeat(self) -> None:
        from_sdk_mismatch = "OrderHeartbeatMismatchError"
        try:
            hb = await self.client.send_order_heartbeat(heartbeat_id=self._heartbeat_id)
        except Exception as exc:  # noqa: BLE001
            if type(exc).__name__ == from_sdk_mismatch and getattr(exc, "heartbeat_id", None) is not None:
                hb = await self.client.send_order_heartbeat(heartbeat_id=exc.heartbeat_id)
            else:
                raise
        self._heartbeat_id = str(getattr(hb, "heartbeat_id", "") or "")
        self.last_heartbeat_ok = time.time()

    async def cancel_everything(self) -> None:
        """Emergency stop: cancel every order this key placed, then sync state."""
        self.cancel_all()
        await self.client.cancel_all()
        for order_id, st in list(self.state.items()):
            if st.submitted and not st.final:
                st.cancel_sent = True
                try:
                    await self._refresh(order_id)
                except Exception as exc:  # noqa: BLE001
                    self._error(f"refresh {order_id}: {exc}")
            elif not st.submitted and not st.final and order_id != self._inflight:
                self._actions = [a for a in self._actions if a[1] != order_id]
                self._finalize(order_id)
            # The in-flight order is cancelled by _submit right after the
            # exchange accepts it (cancel_wanted is already set).

    async def merge(self, condition_id: str, pairs: Decimal) -> bool:
        amount = int((D(pairs) * _UNITS).to_integral_value(rounding=ROUND_DOWN))
        if amount <= 0:
            return False
        handle = await self.client.merge_positions(condition_id=condition_id, amount=amount)
        await handle.wait()
        return True

    async def redeem(self, condition_id: str) -> bool:
        handle = await self.client.redeem_positions(condition_id=condition_id)
        await handle.wait()
        return True

    async def ensure_trading_approvals(self) -> bool:
        """Grant the standard trading allowances if any are missing (gasless)."""
        state = await self.client.get_trading_approvals_state()
        if getattr(state, "is_fully_approved", False):
            return True
        handle = await self.client.setup_trading_approvals()
        await handle.wait()
        state = await self.client.get_trading_approvals_state()
        return bool(getattr(state, "is_fully_approved", False))

    async def collateral_balance(self) -> Decimal:
        info = await self.client.get_balance_allowance(asset_type="COLLATERAL")
        return D(int(info.balance)) / _UNITS

    async def run(self) -> None:
        """Worker: actions as they come, fills every ``poll_s``, heartbeat every 5 s."""
        self._running = True
        next_poll = next_hb = 0.0
        while self._running:
            now = time.monotonic()
            try:
                await self.process_actions()
                if now >= next_poll:
                    next_poll = now + self.poll_s
                    await self.poll()
                if now >= next_hb:
                    next_hb = now + self.heartbeat_s
                    await self.heartbeat()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                self._error(f"{type(exc).__name__}: {exc}")
            await asyncio.sleep(0.05)

    def stop(self) -> None:
        self._running = False

    TRANSIENT = ("ConnectionTerminated", "RemoteProtocolError", "TransportError", "ReadTimeout",
                 "ConnectTimeout", "ConnectError", "ServerDisconnected")

    def _error(self, text: str) -> None:
        if any(word in text for word in self.TRANSIENT):
            # HTTP/2 connections are recycled by the exchange (GOAWAY); the next
            # call reconnects. Keep the record short and say it is harmless.
            text = text.split(":", 1)[0] + ": кратковременный обрыв связи с биржей, переподключение автоматически"
        log.warning("live broker: %s", text)
        self.errors.append(f"{time.strftime('%H:%M:%S', time.gmtime())} {text}"[:300])
        del self.errors[:-50]

    def status(self) -> dict[str, Any]:
        now = time.time()
        return {
            "orders": len(self.orders), "pending_cancel": len(self.ghosts),
            "queued_actions": len(self._actions), "placed": self.placed_count,
            "cancelled": self.cancel_count, "rejected": self.rejected_count,
            "unknown_cancelled": self.unknown_cancelled,
            "unknown_filled": list(self.unknown_filled[-5:]),
            "heartbeat_age_s": round(now - self.last_heartbeat_ok, 1) if self.last_heartbeat_ok else None,
            "poll_age_s": round(now - self.last_poll_ok, 1) if self.last_poll_ok else None,
            "last_error": self.errors[-1] if self.errors else "",
        }
