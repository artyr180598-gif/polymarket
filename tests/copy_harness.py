"""Shared test harness: production copy loop with only the network replaced."""

from __future__ import annotations

import os
import tempfile
from decimal import Decimal

from bot.config import BotConfig
from bot.copy_wallet import DEFAULT_WALLET
from bot.engine import TradingEngine, Window

SLUG = "btc-updown-5m-1700000000"
NOW = 1_000_051.0


def cfg(**overrides) -> BotConfig:
    raw = dict(
        db_path=os.path.join(tempfile.mkdtemp(), "harness.db"),
        auto_start=True,
        bankroll_usd=1000,
        strategy="copy_wallet",
        copy_size_mode="exact",
        min_merge_shares=1.0,
        copy_activity_poll_s=0.0,
        copy_import_positions=False,
    )
    raw.update(overrides)
    return BotConfig(**raw)


def trade(tx: str, *, outcome: str, side: str, price: str, size: str, ts: int, slug: str = SLUG) -> dict:
    return {
        "transactionHash": tx,
        "proxyWallet": DEFAULT_WALLET,
        "side": side,
        "outcome": outcome,
        "price": price,
        "size": size,
        "timestamp": ts,
        "slug": slug,
        "asset": f"tok-{outcome}" if slug == SLUG else f"{slug}-{outcome}",
        "conditionId": "cond",
    }


def activity(kind: str, *, tx: str, outcome: str, size: str, payout: str = "", ts: int = 0) -> dict:
    row = {
        "type": kind,
        "transactionHash": tx,
        "proxyWallet": DEFAULT_WALLET,
        "outcome": outcome,
        "size": size,
        "price": "0",
        "timestamp": ts,
        "slug": SLUG,
        "asset": f"tok-{outcome}",
        "conditionId": "cond",
    }
    if payout:
        row["usdcSize"] = payout
    return row


class _Response:
    def __init__(self, status: int, payload) -> None:
        self.status = status
        self._payload = payload
        self.headers: dict[str, str] = {}

    async def json(self, content_type=None):  # noqa: ANN001
        return self._payload

    async def text(self):
        return ""


class _Context:
    def __init__(self, session, url: str, params: dict) -> None:
        self._session = session
        self._url = url
        self._params = dict(params or {})

    async def __aenter__(self) -> _Response:
        status, payload = self._session.reply(self._url, self._params)
        return _Response(status, payload)

    async def __aexit__(self, *exc) -> bool:
        return False


class FakeSession:
    """Answers like the Data API v2 for the two wallet feeds."""

    def __init__(self) -> None:
        self.trades: list[dict] = []
        self.activity: list[dict] = []
        self.calls: list[tuple[str, dict]] = []
        self.fail_trades = False

    def reply(self, url: str, params: dict) -> tuple[int, object]:
        self.calls.append((url, params))
        if url.endswith("/trades"):
            if self.fail_trades:
                return 503, {}
            return 200, {"data": list(reversed(self.trades)), "pagination": {"has_more": False}}
        if url.endswith("/activity"):
            return 200, {"data": list(reversed(self.activity)), "pagination": {"has_more": False}}
        return 404, {}

    def get(self, url: str, params=None) -> _Context:
        return _Context(self, url, params)

    async def close(self) -> None:
        return None


def window(slug: str = SLUG, *, min_shares: str = "1", fee_rate: str = "0") -> Window:
    return Window(
        slug=slug, asset="BTC", timeframe="5m", condition_id="cond",
        tokens={"Up": "tok-Up", "Down": "tok-Down"} if slug == SLUG
        else {"Up": f"{slug}-Up", "Down": f"{slug}-Down"},
        start_ts=1_000_000, end_ts=1_000_300, tick=Decimal("0.01"),
        min_shares=Decimal(min_shares), fee_rate=Decimal(fee_rate), fee_exponent=Decimal("1"),
    )


def build_engine(session: FakeSession, config: BotConfig | None = None, *, books: dict | None = None,
                 min_shares: str = "1", fee_rate: str = "0", now: float = NOW) -> TradingEngine:
    """Engine on the production code path; network calls answered by fakes.

    ``books``: token -> (bids, asks) as API level dicts. Mutable, so a test can
    change the book between ticks.
    """
    engine = TradingEngine(config or cfg())
    engine._session = session
    engine._clock = lambda: now
    engine.windows[SLUG] = window(min_shares=min_shares, fee_rate=fee_rate)
    book_map = books if books is not None else {
        "tok-Up": ([{"price": "0.60", "size": "10000"}], [{"price": "0.60", "size": "10000"}]),
        "tok-Down": ([{"price": "0.40", "size": "10000"}], [{"price": "0.40", "size": "10000"}]),
    }
    engine._test_books = book_map  # type: ignore[attr-defined]

    async def ensure(slug, **_kwargs):  # noqa: ANN001
        if slug not in engine.windows:
            engine.windows[slug] = window(slug, min_shares=min_shares, fee_rate=fee_rate)
        return engine.windows.get(slug)

    async def book(token: str):
        bids, asks = book_map.get(token, ([], []))
        return list(bids), list(asks)

    async def scale_value():
        return engine._test_wallet_value  # type: ignore[attr-defined]

    engine._test_wallet_value = Decimal("10000")  # type: ignore[attr-defined]
    engine._ensure_window = ensure  # type: ignore[method-assign]
    engine._book = book  # type: ignore[method-assign]
    engine._wallet_portfolio_value = scale_value  # type: ignore[method-assign]
    engine.paused = False
    return engine


def d(value) -> Decimal:
    return Decimal(str(value))
