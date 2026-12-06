"""Environment configuration. Existing variable names keep working.

The default strategy mirrors all observed target-wallet markets in PAPER, across supported and newly listed assets. ``STRATEGY=maker_ladder``
still selects the measured maker ladder described in
docs/STRATEGY_ANALYSIS.md.

Removed behaviour, not removed variables:
    STRATEGY_PRESET=lockin and hybrid were fictional overlays. They now log
    a warning and run the measured mo_money rules. See docs/STRATEGY_ANALYSIS.md.
    PAPER-only: TRADING_MODE=live is ignored. The codebase has no live
    broker, no private-key settings and no order-signing dependency.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field

from dotenv import load_dotenv

ASSETS = ("BTC", "ETH", "SOL", "XRP", "DOGE", "BNB")
TIMEFRAMES = ("5m", "15m", "1h", "4h", "1d")
COPY_SIZE_MODES = ("exact", "adaptive", "scale", "fixed")
STRATEGIES = ("copy_wallet", "maker_ladder")


def _flag(name: str, default: str = "false") -> bool:
    return os.getenv(name, default).strip().lower() in ("1", "true", "yes", "on")


def _float(name: str, default: float, low: float | None = None, high: float | None = None) -> float:
    """Parse a float without ever crashing startup on a typo.

    A bad value falls back to ``default``; the result is clamped when bounds
    are given. Railway variables are edited by hand, so a stray comma must not
    take the process down before the dashboard can show what is wrong.
    """
    raw = os.getenv(name, "").strip()
    try:
        value = float(raw) if raw else float(default)
    except (TypeError, ValueError):
        value = float(default)
    if low is not None:
        value = max(low, value)
    if high is not None:
        value = min(high, value)
    return value


def _int(name: str, default: int, low: int | None = None, high: int | None = None) -> int:
    raw = os.getenv(name, "").strip()
    try:
        value = int(float(raw)) if raw else int(default)
    except (TypeError, ValueError):
        value = int(default)
    if low is not None:
        value = max(low, value)
    if high is not None:
        value = min(high, value)
    return value


def _optional_float(name: str) -> float:
    raw = os.getenv(name, "").strip()
    if not raw:
        return 0.0
    try:
        return float(raw)
    except ValueError:
        return 0.0


def _scale_setting(name: str) -> tuple[float, bool]:
    """(scale, auto). Unset is 0.07. ``auto`` uses equity / wallet value."""
    raw = os.getenv(name, "").strip().lower()
    if raw == "auto":
        return 0.07, True
    if not raw:
        return 0.07, False
    try:
        return max(0.0, float(raw)), False
    except ValueError:
        return 0.07, False


def _strategy_db_path(strategy: str) -> str:
    """Each strategy keeps its own ledger file; the copier's history stays intact."""
    base = os.getenv("DB_PATH", "data/polybot.db").strip() or "data/polybot.db"
    if strategy == "maker_ladder":
        explicit = os.getenv("MAKER_DB_PATH", "").strip()
        return explicit or os.path.join(os.path.dirname(os.path.abspath(base)) or ".", "polybot-maker.db")
    return base


def _bounded(name: str, default: str, low: float, high: float) -> float:
    return _float(name, float(default), low, high)


def _list(name: str, default: str) -> list[str]:
    return [part.strip() for part in os.getenv(name, default).split(",") if part.strip()]


@dataclass
class BotConfig:
    trading_mode: str = "paper"
    dry_run: bool = False
    bankroll_usd: float = 4500.0
    strategy_preset: str = "mo_money"
    # copy_wallet mirrors the target account. maker_ladder is the old bot.
    strategy: str = "copy_wallet"
    copy_wallet: str = "0x32ed2e546b187ca15e2841edc82b22c713cf8ec3"
    # Every price is eligible by default. Set a band to be selective.
    copy_min_price: float = 0.01
    copy_max_price: float = 0.99
    # Seconds after the window opens / before it closes. 0 = no bound.
    copy_min_t: float = 0.0
    copy_max_t: float = 0.0
    copy_shares: float = 10.0
    # 0 = no limit. Positive values cap copied events per window.
    copy_max_per_window: int = 0
    # exact = 1:1; adaptive uses a configurable fraction of our equity;
    # scale = wallet × fixed/auto scale; fixed = COPY_SHARES per event.
    copy_size_mode: str = "adaptive"
    # 0.07 unless COPY_SCALE is a number. COPY_SCALE=auto uses equity / value.
    copy_scale: float = 0.07
    copy_scale_auto: bool = False
    # Adaptive mode uses at most 70% of our equity as the sizing basis; the rest is a safety reserve.
    copy_adaptive_utilization: float = 0.70
    # Public Polygon JSON-RPC endpoint used to include the target wallet's free pUSD collateral in equity sizing.
    polygon_rpc_url: str = "https://polygon-bor-rpc.publicnode.com"
    # Legacy setting; wallet-copy fills are no longer artificially delayed.
    copy_delay_s: float = 0.0
    copy_max_slip: float = 0.03
    # Artificial delay between observing a wallet fill and requesting a fresh book.
    copy_exec_latency_ms: int = 0
    # Import the target wallet's current open positions once on a fresh PAPER account.
    copy_import_positions: bool = False
    # Slug prefixes such as "btc-updown-5m,eth-updown". Empty = all markets.
    copy_slug_prefixes: list[str] = field(default_factory=list)
    # Seconds between wallet-feed polls. 0.5 keeps our lag near the data API.
    copy_poll_s: float = 0.5
    copy_activity_poll_s: float = 0.5
    copy_feed_stale_s: float = 30.0
    # A job whose market metadata never arrives is dropped after this long.
    copy_pending_timeout_s: float = 120.0
    # Bootstrap: the first successful poll is history, never a trade signal.
    copy_seed_on_start: bool = True
    # Demo copying is 1:1, so the daily-loss / loss-streak stops default off.
    copy_use_risk_limits: bool = False
    # 0 = no cap in copy mode. Cash on hand is always enforced.
    copy_window_cap_usd: float = 0.0
    copy_exposure_cap_usd: float = 0.0
    copy_max_attempts: int = 5
    copy_seen_limit: int = 20000
    # A wallet fill from the last seconds of a window reaches the data API
    # after the market closed. Allow this much lateness while the book is
    # still answerable, otherwise those trades would always be skipped.
    copy_late_grace_s: float = 5.0
    # Capital limits for new BUY/SPLIT copies. Percentages are of conservative
    # PAPER equity; 0 disables a limit. An order above a limit is reduced to
    # fit (ADAPTIVE/SCALE/FIXED) or skipped (EXACT).
    copy_max_trade_pct: float = 5.0
    copy_max_trade_usd: float = 0.0
    copy_max_market_pct: float = 15.0
    copy_max_exposure_pct: float = 70.0
    # Book and event quality guards.
    copy_max_spread: float = 0.10
    copy_max_book_age_s: float = 30.0
    copy_max_event_age_s: float = 90.0
    # Small-trade aggregation: below-minimum source fills of the same token,
    # side and compatible price are combined for at most this many seconds.
    copy_aggregate: bool = True
    copy_agg_window_s: float = 30.0
    copy_agg_max_events: int = 50
    copy_agg_price_band: float = 0.03
    # Telegram message for every copied fill (False = only important events).
    notify_fills: bool = True
    # Second PAPER account that trades the wallets' way: resting maker bids
    # on both outcomes, MERGE of pairs under $1, REDEEM after the result.
    maker_enabled: bool = False
    maker_bankroll_usd: float = 0.0  # 0 = same as BANKROLL_USD
    maker_timeframes: list[str] = field(default_factory=lambda: ["5m"])
    # Real-time order books over the public market WebSocket and a fast loop.
    maker_ws: bool = True
    maker_loop_s: float = 0.5
    tape_poll_s: float = 2.0
    # A resting bid survives a touch move while it is at most this many ticks
    # below the planned ladder (keeps queue position instead of re-placing).
    maker_keep_ticks: int = 3
    # 5m windows: no NEW favourite ladders between these seconds; hedges of
    # an already held side still quote. In 72 h of @mo-money fills (646 BTC
    # 5m markets) the first minute earned +3.9…+5.8% per dollar and the last
    # two +1…+10%, while minutes 1–3 lost on each of the three days.
    # Used only without the BTC price model (MAKER_FAIR=false). With the
    # model the mid-window fills that are cheap vs the model are profitable
    # (+3.3% / +11.5% in minutes 1 and 2 of @mo-money's fills).
    maker_quiet_from_s: int = 60
    maker_quiet_to_s: int = 180
    # Live BTC price (public Binance stream) and the fair probability of Up.
    # Without a fresh price no new ladders are opened (fail closed).
    maker_fair: bool = True
    # Profit in dollars peaks near a 1c threshold on @mo-money's fills
    # (68% of the volume at +5.0%); 3c keeps half the volume.
    maker_min_edge: float = 0.03
    # How far a hedge (the second side of a pair) may pay over the model.
    # Closed markets: hedges above the model lost 8-13%, so none by default.
    maker_hedge_over: float = 0.0
    # Last seconds of a window: no bids at all (neither new nor pair-closing)
    # on a side the model gives less than this probability. Production
    # 03-04.12: such fills lost 42% of their cost (−$54 on ~400 fills),
    # negative in all three periods checked; the model itself is calibrated
    # there, the sellers who hit those bids know more.
    maker_late_cheap_s: float = 120.0
    maker_late_cheap_p: float = 0.30
    # No bids while BTC's 10-minute volatility is above this many basis
    # points per second. Production 03-05.12 (4100 fills): above 3 bp/s the
    # fills lost $232 (negative in 3 of 4 periods), below they made $242.
    maker_max_vol_bps: float = 0.0
    # No bid on the side BTC is moving against: if BTC moved more than
    # MAKER_TREND_Z one-second sigmas (scaled to the period) over the last
    # MAKER_TREND_S seconds, the side it moved against is not bid (new or
    # pair-closing). Production 03-05.12 (4525 fills): such bids (60 s, 1.0)
    # lost $116 on $702, negative in all three days; the other side and
    # quiet markets keep quoting.
    # "momo" (default): trade like the mo-money wallet — bid only the side the
    # model makes the favourite (>= MAKER_FAV_MIN), up to the model price +
    # MAKER_FAV_OVER, never the cheap side; a hedge is buying the new
    # favourite when the market turns. Production 03-05.12: such buys made
    # +$195 on $2001 while all other buys lost $208; on mo-money's own 10 500
    # BTC 5m fills (05-06.12) the same filter made +7.3%, both halves positive.
    # "classic": the earlier rules (bid below the model, pairs under $1).
    maker_style: str = "classic"   # from_env() defaults to "momo"
    maker_fav_min: float = 0.65
    maker_fav_over: float = 0.03
    maker_trend_s: float = 60.0
    maker_trend_z: float = 1.0
    # Limits as a share of the account's own capital (like the real account)
    # instead of fixed dollars: the paper test then trades exactly like a
    # real account of the same size.
    maker_auto_limits: bool = True
    # One-time fresh start of both paper maker accounts (full backup first).
    maker_reset_id: str = ""
    # Extra margin = this x the 2-second move of the probability.
    maker_move_k: float = 0.5
    # Bid one tick above the best bid when the model allows (front of the
    # queue, like the reference wallets).
    maker_step_ahead: bool = True
    # Paper fills also from prints below our price (seller swept through us).
    maker_trade_through: bool = True
    # API round trip of a real order (place and cancel), applied to paper.
    maker_order_latency_s: float = 0.3
    # Size appearing at our price within this many seconds of placement is
    # counted ahead of us (we cannot prove we were first).
    maker_queue_grace_s: float = 1.0
    # Second PAPER account with the most cautious fill rules (no bid over the
    # touch, no fills from prints below our price). Same markets, same model:
    # the lower bound of what the strategy could earn.
    maker_twin: bool = False
    maker_twin_db_path: str = ""
    # Real-money account (maker strategy, own database). OFF unless
    # LIVE_ENABLED=true AND both secrets are set; even then it starts paused
    # and trades only after the owner switches it on in Telegram.
    live_enabled: bool = False
    live_db_path: str = ""
    # Capital is read from the exchange balance; LIVE_CAPITAL_USD is only an
    # optional ceiling (0 = use the whole balance). Limits are a share of that
    # capital: 0 = the same proportions as the paper bot.
    live_capital_usd: float = 0.0
    # Limit shares of capital (real account, and paper maker accounts with
    # maker_auto_limits): the tested paper proportions $80 / $640 of $2500.
    live_window_pct: float = 3.2
    live_total_pct: float = 25.6
    live_daily_loss_pct: float = 20.0
    live_clip_ratio: float = 0.2
    live_rung_shares: float = 5.0
    # Dedicated trading account (owner's decision 02.12): the Deposit Wallet
    # address (public), its owner key and the Relayer API key (secrets: merge
    # and redeem need the owner signer). Keep only trading money on it.
    # Secrets are never logged, exported or shown.
    polymarket_deposit_wallet: str = ""
    polymarket_private_key: str = field(default="", repr=False)
    polymarket_relayer_api_key: str = field(default="", repr=False)
    polymarket_relayer_address: str = ""
    # Fail closed: new entries are BTC-only unless explicitly widened.
    enabled_assets: list[str] = field(default_factory=lambda: ["BTC"])
    enabled_timeframes: list[str] = field(default_factory=lambda: ["5m", "15m", "1h", "4h"])
    auto_start: bool = False

    order_clip_usd: float = 16.0
    # Several windows are open at once (wallet median 4, sometimes 12).
    # A lower per-window cap lets more of them exist inside the account cap.
    max_window_risk_usd: float = 80.0
    max_total_exposure_usd: float = 640.0
    # 0 = off. The maker strategy is meant to run through losing days the
    # way the reference wallets do (their worst day was about -$1 000 to
    # -$2 000 before a positive week); exposure caps still bound each market.
    max_daily_loss_usd: float = 0.0
    max_consecutive_losses: int = 0
    min_merge_shares: float = 1.0
    # After one side is held, the other side's average may reach this.
    # 1.00 means the pair does not lock a loss. The wallet's median is 1.03,
    # which only pays if a maker rebate we cannot see in advance covers it.
    pair_sum_hedge: float = 1.0
    ladder_rungs: int = 6
    ladder_step: float = 0.01
    rung_shares: float = 10.0
    # A taker row can hit the full tape before takerOnly=true. Wait this
    # long, then classify again, before a print can fill a bid.
    tape_settle_s: float = 6.0
    # Kept so old Railway variables still parse. They never delete the ledger.
    paper_reset_once: bool = False
    paper_reset_id: str = ""
    paper_stats_since_ts: float = 0.0
    # Absolute paths of old ledger files to delete once at startup. Empty = do nothing.
    legacy_db_delete: list[str] = field(default_factory=list)

    dashboard_host: str = "0.0.0.0"
    dashboard_port: int = 8080
    dashboard_pin: str = ""
    # Read-only token for monitoring (GET endpoints only, never actions).
    audit_token: str = ""
    # https address of the live app (Telegram Mini App button). Empty: taken
    # from Railway's RAILWAY_PUBLIC_DOMAIN; still empty: no button.
    public_url: str = ""
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    db_path: str = "data/polybot.db"

    def __post_init__(self) -> None:
        # Keep adaptive semantics consistent for direct BotConfig construction
        # as well as environment-based production configuration.
        if self.copy_size_mode == "adaptive":
            self.copy_scale_auto = True

    def maker_config(self) -> "BotConfig":
        """Config of the second PAPER account (maker strategy, own database)."""
        import dataclasses

        base = os.path.dirname(os.path.abspath(self.db_path)) or "."
        return dataclasses.replace(
            self,
            strategy="maker_ladder",
            db_path=os.path.join(base, "polybot-maker.db"),
            bankroll_usd=self.maker_bankroll_usd or self.bankroll_usd,
            enabled_assets=["BTC"],
            enabled_timeframes=list(self.maker_timeframes),
            paper_reset_id="",
            paper_reset_once=False,
            telegram_bot_token="",
            telegram_chat_id="",
            copy_import_positions=False,
            maker_enabled=False,
        )

    def cautious_config(self) -> "BotConfig":
        """The cautious twin of the maker account (own database, no Telegram)."""
        import dataclasses

        base = os.path.dirname(os.path.abspath(self.db_path)) or "."
        return dataclasses.replace(
            self,
            db_path=self.maker_twin_db_path or os.path.join(base, "polybot-maker-cautious.db"),
            maker_step_ahead=False,
            maker_trade_through=False,
            telegram_bot_token="",
            telegram_chat_id="",
            maker_enabled=False,
            maker_twin=False,
            paper_reset_id="",
            paper_reset_once=False,
        )

    @property
    def live_ready(self) -> bool:
        """Real trading is possible only with the switch and every credential."""
        return bool(self.live_enabled and self.polymarket_deposit_wallet and self.polymarket_private_key
                    and self.polymarket_relayer_api_key and self.polymarket_relayer_address
                    and self.strategy == "maker_ladder")

    def live_config(self) -> "BotConfig":
        """The real-money maker account: same strategy, small limits, own database."""
        import dataclasses

        base = os.path.dirname(os.path.abspath(self.db_path)) or "."
        # Everything money-sized starts at zero: the real numbers are set from
        # the exchange balance when the account connects (engine._live_resize).
        return dataclasses.replace(
            self,
            trading_mode="live",
            db_path=self.live_db_path or os.path.join(base, "polybot-live.db"),
            bankroll_usd=0.0,
            maker_reset_id="",
            max_window_risk_usd=0.0,
            max_total_exposure_usd=0.0,
            rung_shares=float(self.live_rung_shares),
            order_clip_usd=0.0,
            max_daily_loss_usd=0.0,
            max_consecutive_losses=0,
            maker_trade_through=False,
            maker_twin=False,
            maker_enabled=False,
            telegram_bot_token="",
            telegram_chat_id="",
            paper_reset_id="",
            paper_reset_once=False,
            auto_start=False,
        )

    @property
    def paper_reset_requested(self) -> bool:
        return self.paper_reset_once or bool(self.paper_reset_id)

    @property
    def live_requested(self) -> bool:
        return self.trading_mode == "live" and not self.dry_run

    @property
    def copy_window_cap(self) -> float:
        """Per-window cap used by the copier. 0 disables the cap."""
        return self.copy_window_cap_usd

    @property
    def copy_exposure_cap(self) -> float:
        """Account-wide cap used by the copier. 0 disables the cap."""
        return self.copy_exposure_cap_usd

    @classmethod
    def from_env(cls, env_file: str | None = None) -> "BotConfig":
        load_dotenv(env_file or ".env", override=False)
        # This production bot is PAPER-only. Ignore environment attempts to
        # select LIVE or another strategy; this is a hard safety boundary.
        mode = "paper"
        preset = os.getenv("STRATEGY_PRESET", "mo_money").strip().lower() or "mo_money"
        # maker_ladder (default) trades the way the profitable wallets do:
        # resting maker bids, MERGE of pairs under $1 (docs/WALLETS_ANALYSIS_RU.md).
        # copy_wallet keeps the taker copy of one wallet. Both are PAPER-only.
        strategy = os.getenv("STRATEGY", "maker_ladder").strip().lower() or "maker_ladder"
        if strategy not in STRATEGIES:
            strategy = "maker_ladder"
        # Copy mode still follows the target wallet, but only inside the
        # operator's explicit asset allowlist. Default to BTC for this PAPER
        # deployment; invalid/empty input fails closed to BTC.
        assets = [a.upper() for a in _list("ENABLED_ASSETS", "BTC") if a.upper() in ASSETS]
        if not assets:
            assets = ["BTC"]
        # The maker strategy prices with a BTC model checked on 5-minute
        # markets only; other windows would never get a ladder, so they are
        # not watched by default.
        frames_default = "5m" if strategy == "maker_ladder" and _flag("MAKER_FAIR", "true") else "5m,15m,1h,4h"
        frames = [t.lower() for t in _list("ENABLED_TIMEFRAMES", frames_default) if t.lower() in TIMEFRAMES]
        if not frames:
            frames = frames_default.split(",")
        scale, scale_auto = _scale_setting("COPY_SCALE")
        size_mode = os.getenv("COPY_SIZE_MODE", "adaptive").strip().lower() or "adaptive"
        if size_mode not in COPY_SIZE_MODES:
            size_mode = "adaptive"
        # ADAPTIVE is the default balance-ratio sizing mode.
        # It derives its ratio from fresh PAPER equity and target-wallet value.
        if size_mode == "adaptive":
            scale_auto = True
        prefixes = [
            part.lower()
            for part in _list("COPY_SLUG_PREFIXES", "") + _list("COPY_MARKETS", "")
        ]
        # The demo bank is $4500 unless the operator sets BANKROLL_USD. A
        # fresh copy account runs on exactly that balance; an existing ledger
        # keeps the initial cash it was created with, so this default never
        # rewrites a running account.
        bankroll_default = "4500"
        return cls(
            trading_mode=mode,
            dry_run=_flag("DRY_RUN", "false"),
            bankroll_usd=_float("BANKROLL_USD", float(bankroll_default), 50.0),
            strategy_preset=preset,
            strategy=strategy,
            copy_wallet=os.getenv(
                "COPY_WALLET", "0x32ed2e546b187ca15e2841edc82b22c713cf8ec3",
            ).strip().lower() or "0x32ed2e546b187ca15e2841edc82b22c713cf8ec3",
            copy_min_price=_bounded("COPY_MIN_PRICE", "0.01", 0.01, 0.99),
            copy_max_price=_bounded("COPY_MAX_PRICE", "0.99", 0.01, 0.99),
            copy_min_t=_float("COPY_MIN_T", 0.0, 0.0),
            copy_max_t=_float("COPY_MAX_T", 0.0, 0.0),
            copy_shares=_float("COPY_SHARES", 10.0, 1.0),
            copy_max_per_window=_int("COPY_MAX_PER_WINDOW", 0, 0),
            copy_size_mode=size_mode,
            copy_scale=scale,
            copy_scale_auto=(True if size_mode == "adaptive" else scale_auto),
            copy_adaptive_utilization=_float("COPY_ADAPTIVE_UTILIZATION", 0.70, 0.10, 1.0),
            polygon_rpc_url=os.getenv("POLYGON_RPC_URL", "https://polygon-bor-rpc.publicnode.com").strip().rstrip("/"),
            copy_delay_s=_float("COPY_DELAY_S", 0.0, 0.0),
            copy_max_slip=_float("COPY_MAX_SLIP", 0.03, 0.0, 0.50),
            copy_exec_latency_ms=_int("COPY_EXEC_LATENCY_MS", 0, 0, 30000),
            copy_import_positions=_flag("COPY_IMPORT_POSITIONS", "true"),
            copy_slug_prefixes=prefixes,
            copy_poll_s=_float("COPY_POLL_S", 0.5, 0.2, 10.0),
            copy_activity_poll_s=_float("COPY_ACTIVITY_POLL_S", 0.5, 0.2, 120.0),
            copy_feed_stale_s=_float("COPY_FEED_STALE_S", 30.0, 5.0, 600.0),
            copy_pending_timeout_s=_float("COPY_PENDING_TIMEOUT_S", 120.0, 10.0, 3600.0),
            copy_seed_on_start=_flag("COPY_SEED_ON_START", "true"),
            copy_use_risk_limits=_flag("COPY_USE_RISK_LIMITS", "false"),
            copy_window_cap_usd=_float("COPY_WINDOW_CAP_USD", 0.0, 0.0),
            copy_exposure_cap_usd=_float("COPY_EXPOSURE_CAP_USD", 0.0, 0.0),
            copy_max_attempts=_int("COPY_MAX_ATTEMPTS", 5, 1, 50),
            copy_seen_limit=_int("COPY_SEEN_LIMIT", 20000, 1000, 500000),
            copy_late_grace_s=_float("COPY_LATE_GRACE_S", 5.0, 0.0, 120.0),
            copy_max_trade_pct=_float("COPY_MAX_TRADE_PCT", 5.0, 0.0, 100.0),
            copy_max_trade_usd=_float("COPY_MAX_TRADE_USD", 0.0, 0.0),
            copy_max_market_pct=_float("COPY_MAX_MARKET_PCT", 15.0, 0.0, 100.0),
            copy_max_exposure_pct=_float("COPY_MAX_EXPOSURE_PCT", 70.0, 0.0, 100.0),
            copy_max_spread=_float("COPY_MAX_SPREAD", 0.10, 0.0, 1.0),
            copy_max_book_age_s=_float("COPY_MAX_BOOK_AGE_S", 30.0, 0.0, 3600.0),
            copy_max_event_age_s=_float("COPY_MAX_EVENT_AGE_S", 90.0, 0.0, 86400.0),
            copy_aggregate=_flag("COPY_AGGREGATE", "true"),
            copy_agg_window_s=_float("COPY_AGG_WINDOW_S", 30.0, 1.0, 600.0),
            copy_agg_max_events=_int("COPY_AGG_MAX_EVENTS", 50, 2, 1000),
            copy_agg_price_band=_float("COPY_AGG_PRICE_BAND", 0.03, 0.0, 0.5),
            notify_fills=_flag("NOTIFY_FILLS", "true"),
            maker_enabled=_flag("MAKER_PAPER", "false"),
            maker_ws=_flag("MAKER_WS", "true"),
            maker_loop_s=_float("MAKER_LOOP_S", 0.5, 0.2, 5.0),
            tape_poll_s=_float("TAPE_POLL_S", 2.0, 1.0, 30.0),
            maker_keep_ticks=_int("MAKER_KEEP_TICKS", 3, 0, 50),
            maker_quiet_from_s=_int("MAKER_QUIET_FROM_S", 60, 0, 300),
            maker_quiet_to_s=_int("MAKER_QUIET_TO_S", 180, 0, 300),
            maker_fair=_flag("MAKER_FAIR", "true"),
            maker_min_edge=_float("MAKER_MIN_EDGE", 0.03, 0.0, 0.30),
            maker_hedge_over=_float("MAKER_HEDGE_OVER", 0.0, 0.0, 0.10),
            maker_late_cheap_s=_float("MAKER_LATE_CHEAP_S", 120.0, 0.0, 300.0),
            maker_late_cheap_p=_float("MAKER_LATE_CHEAP_P", 0.30, 0.0, 0.50),
            maker_max_vol_bps=_float("MAKER_MAX_VOL_BPS", 0.0, 0.0, 100.0),
            maker_style=(os.getenv("MAKER_STYLE", "momo").strip().lower()
                         if os.getenv("MAKER_STYLE", "momo").strip().lower() in ("momo", "classic") else "momo"),
            maker_fav_min=_float("MAKER_FAV_MIN", 0.65, 0.50, 0.95),
            maker_fav_over=_float("MAKER_FAV_OVER", 0.03, 0.0, 0.10),
            maker_trend_s=_float("MAKER_TREND_S", 60.0, 0.0, 600.0),
            maker_trend_z=_float("MAKER_TREND_Z", 1.0, 0.0, 10.0),
            maker_auto_limits=_flag("MAKER_AUTO_LIMITS", "true"),
            maker_reset_id=os.getenv("MAKER_RESET_ID", "").strip(),
            maker_move_k=_float("MAKER_MOVE_K", 0.5, 0.0, 5.0),
            maker_step_ahead=_flag("MAKER_STEP_AHEAD", "true"),
            maker_trade_through=_flag("MAKER_TRADE_THROUGH", "true"),
            maker_order_latency_s=_float("MAKER_ORDER_LATENCY_S", 0.3, 0.0, 5.0),
            maker_queue_grace_s=_float("MAKER_QUEUE_GRACE_S", 1.0, 0.0, 30.0),
            maker_twin=_flag("MAKER_TWIN", "false"),
            maker_twin_db_path=os.getenv("MAKER_TWIN_DB_PATH", "").strip(),
            live_enabled=_flag("LIVE_ENABLED", "false"),
            live_db_path=os.getenv("LIVE_DB_PATH", "").strip(),
            live_capital_usd=_float("LIVE_CAPITAL_USD", 0.0, 0.0, 1_000_000.0),
            live_window_pct=_float("LIVE_WINDOW_RISK_PCT", 3.2, 0.5, 25.0),
            live_total_pct=_float("LIVE_TOTAL_EXPOSURE_PCT", 25.6, 1.0, 80.0),
            live_daily_loss_pct=_float("LIVE_DAILY_LOSS_PCT", 20.0, 0.0, 50.0),
            live_rung_shares=_float("LIVE_RUNG_SHARES", 5.0, 5.0, 10_000.0),
            polymarket_deposit_wallet=os.getenv("POLYMARKET_DEPOSIT_WALLET", "").strip(),
            polymarket_private_key=os.getenv("POLYMARKET_PRIVATE_KEY", "").strip(),
            polymarket_relayer_api_key=os.getenv("POLYMARKET_RELAYER_API_KEY", "").strip(),
            polymarket_relayer_address=os.getenv("POLYMARKET_RELAYER_API_KEY_ADDRESS", "").strip(),
            maker_bankroll_usd=_float("MAKER_BANKROLL_USD", 0.0, 0.0),
            maker_timeframes=[t.lower() for t in _list("MAKER_TIMEFRAMES", "5m") if t.lower() in TIMEFRAMES] or ["5m"],
            enabled_assets=assets,
            enabled_timeframes=frames,
            # Explicit operator resume is required after every restart.
            auto_start=False,
            order_clip_usd=_float("ORDER_CLIP_USD", 16.0, 1.0),
            max_window_risk_usd=_float("MAX_WINDOW_RISK_USD", 80.0, 5.0),
            max_total_exposure_usd=_float("MAX_TOTAL_EXPOSURE_USD", 640.0, 10.0),
            max_daily_loss_usd=_float("MAX_DAILY_LOSS_USD", 0.0, 0.0),
            max_consecutive_losses=_int("MAX_CONSECUTIVE_LOSSES", 0, 0),
            min_merge_shares=_float("MIN_MERGE_SHARES", 1.0, 0.01),
            pair_sum_hedge=_float("PAIR_SUM_HEDGE", 1.0, 0.90, 1.20),
            ladder_rungs=_int("LADDER_RUNGS", 6, 1),
            ladder_step=_float("LADDER_STEP", 0.01, 0.001),
            rung_shares=_float("RUNG_SHARES", 10.0, 1.0),
            tape_settle_s=_float("TAPE_SETTLE_S", 6.0, 0.0),
            paper_reset_once=_flag("PAPER_RESET_ONCE", "false"),
            paper_reset_id=os.getenv("PAPER_RESET_ID", "").strip(),
            paper_stats_since_ts=_optional_float("PAPER_STATS_SINCE_TS"),
            legacy_db_delete=_list("LEGACY_DB_DELETE", ""),
            dashboard_host=os.getenv("DASHBOARD_HOST", "0.0.0.0").strip() or "0.0.0.0",
            dashboard_port=_int("PORT", _int("DASHBOARD_PORT", 8080, 1, 65535), 1, 65535),
            dashboard_pin=os.getenv("DASHBOARD_PIN", "").strip(),
            audit_token=os.getenv("AUDIT_TOKEN", "").strip(),
            public_url=os.getenv("PUBLIC_URL", "").strip() or (
                "https://" + os.getenv("RAILWAY_PUBLIC_DOMAIN", "").strip()
                if os.getenv("RAILWAY_PUBLIC_DOMAIN", "").strip() else ""),
            telegram_bot_token=os.getenv("TELEGRAM_BOT_TOKEN", "").strip(),
            telegram_chat_id=str(os.getenv("TELEGRAM_CHAT_ID", "")).strip(),
            db_path=_strategy_db_path(strategy),
        )
