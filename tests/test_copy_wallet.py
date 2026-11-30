"""Exact paper copy: wallet filter, scale, book, skips, and a tape replay."""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import time
import unittest
import urllib.request
from decimal import Decimal
from unittest.mock import patch

from bot.accounting import Portfolio
from bot.config import BotConfig
from bot.copy_wallet import (
    DEFAULT_WALLET,
    CopyBook,
    ShadowBook,
    fee_for_lifts,
    is_target_wallet,
    event_key,
    is_valid_wallet_address,
    scale_size,
    walk_book,
)
from bot.engine import OrderBookNotFound, TradingEngine, Window
from bot.fees import taker_fee_usdc


def _cfg(**overrides) -> BotConfig:
    raw = dict(
        db_path=os.path.join(tempfile.mkdtemp(), "t.db"),
        auto_start=True,
        bankroll_usd=1000,
        strategy="copy_wallet",
        copy_scale=0.1,
        copy_size_mode="scale",
        copy_delay_s=1,
        # These tests pin other behaviour; the percentage capital limits have
        # their own tests in test_risk_limits.py.
        copy_max_trade_pct=0.0,
        copy_max_market_pct=0.0,
        copy_max_exposure_pct=0.0,
    )
    raw.update(overrides)
    return BotConfig(**raw)


def _buy(
    tx: str,
    *,
    outcome: str = "Up",
    side: str = "BUY",
    price: str = "0.70",
    size: str = "100",
    ts: int = 1_000_100,
    slug: str = "btc-updown-5m-1000000",
    wallet: str = DEFAULT_WALLET,
) -> dict:
    return {
        "transaction_hash": tx,
        "proxy_wallet": wallet,
        "side": side,
        "outcome": outcome,
        "price": price,
        "size": size,
        "timestamp": ts,
        "slug": slug,
        "token_id": "tok-" + (outcome or "x"),
        "condition_id": "cond",
        "type": "TRADE",
    }


class AdaptiveConfigTests(unittest.TestCase):
    def test_polygon_collateral_balance_decodes_six_decimal_pusd(self) -> None:
        raw = hex(123_456_789)
        self.assertEqual(
            TradingEngine._decode_erc20_balance({"result": raw}),
            Decimal("123.456789"),
        )
        self.assertIsNone(TradingEngine._decode_erc20_balance({"error": "rpc unavailable"}))
        self.assertIsNone(TradingEngine._decode_erc20_balance({"result": "not-hex"}))

    def test_adaptive_wallet_value_includes_positions_and_free_pusd(self) -> None:
        class Response:
            def __init__(self, payload):
                self.status = 200
                self.payload = payload

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                return False

            async def json(self, content_type=None):
                return self.payload

        class Session:
            def get(self, *_args, **_kwargs):
                return Response({"data": {"value": "123.45"}})

            def post(self, *_args, **_kwargs):
                return Response({"result": hex(456_000_000)})

        engine = TradingEngine(_cfg(copy_size_mode="adaptive"))
        engine._session = Session()  # type: ignore[assignment]
        value = asyncio.run(engine._wallet_portfolio_value())
        self.assertEqual(value, Decimal("579.45"))

    def test_adaptive_wallet_value_fails_closed_when_rpc_balance_is_missing(self) -> None:
        class Response:
            def __init__(self, payload):
                self.status = 200
                self.payload = payload

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                return False

            async def json(self, content_type=None):
                return self.payload

        class Session:
            def get(self, *_args, **_kwargs):
                return Response({"data": {"value": "123.45"}})

            def post(self, *_args, **_kwargs):
                return Response({"error": {"message": "RPC unavailable"}})

        engine = TradingEngine(_cfg(copy_size_mode="adaptive"))
        engine._session = Session()  # type: ignore[assignment]
        self.assertIsNone(asyncio.run(engine._wallet_portfolio_value()))

    def test_adaptive_mode_forces_live_equity_ratio_even_with_numeric_copy_scale(self) -> None:
        with patch.dict(os.environ, {"COPY_SIZE_MODE": "adaptive", "COPY_SCALE": "0.02"}):
            cfg = BotConfig.from_env(env_file="/dev/null")
        self.assertEqual(cfg.copy_size_mode, "adaptive")
        self.assertTrue(cfg.copy_scale_auto)

    def test_direct_adaptive_config_also_enables_automatic_ratio(self) -> None:
        cfg = BotConfig(copy_size_mode="adaptive", copy_scale=0.02)
        self.assertTrue(cfg.copy_scale_auto)


class PositionImportTests(unittest.TestCase):
    def test_adaptive_import_accepts_wallet_with_no_open_positions(self) -> None:
        cfg = _cfg(copy_size_mode="adaptive", copy_import_positions=True, bankroll_usd=1500)
        engine = TradingEngine(cfg)

        async def no_positions():
            return []

        async def scale_must_not_be_requested(_now):
            raise AssertionError("empty wallet snapshot must not require target value")

        engine._fetch_wallet_positions = no_positions  # type: ignore[method-assign]
        engine._copy_scale = scale_must_not_be_requested  # type: ignore[method-assign]
        self.assertTrue(asyncio.run(engine._import_wallet_positions()))
        self.assertTrue(engine.ledger.wallet_positions_imported("paper", cfg.copy_wallet))

    def test_adaptive_position_import_scales_shares_and_opening_value(self) -> None:
        cfg = _cfg(copy_size_mode="adaptive", copy_import_positions=True, bankroll_usd=1000)
        engine = TradingEngine(cfg)
        slug = "btc-updown-5m-1000000"

        async def positions():
            return [{
                "slug": slug,
                "condition_id": "condition-1",
                "outcome": "Up",
                "current_size": "100",
                "current_value": "80",
                "last_event_at": 1_000_100,
                "redeemable": False,
            }]

        async def ratio(_now):
            return Decimal("0.10")

        engine._fetch_wallet_positions = positions  # type: ignore[method-assign]
        engine._copy_scale = ratio  # type: ignore[method-assign]

        imported = asyncio.run(engine._import_wallet_positions())

        self.assertTrue(imported)
        lot = engine.portfolio.markets[slug].lot("Up")
        self.assertEqual(lot.shares, Decimal("10"))
        self.assertEqual(lot.cost, Decimal("8"))
        self.assertEqual(engine.portfolio.cash, Decimal("992"))
        self.assertEqual(engine._copy_position_seed_at_by_slug[f"{slug}|Up"], 1_000_100)
        self.assertTrue(engine.ledger.wallet_positions_imported("paper", cfg.copy_wallet))


class WalletFilterTests(unittest.TestCase):
    def test_environment_defaults_match_paper_bankroll_asset_scope_and_pause(self) -> None:
        with patch.dict(os.environ, {
            "ENABLED_ASSETS": "BTC",
            "BANKROLL_USD": "4500",
            "AUTO_START": "false",
            "TRADING_MODE": "live",
        }, clear=False):
            cfg = BotConfig.from_env(env_file="/dev/null")
        self.assertEqual(cfg.enabled_assets, ["BTC"])
        self.assertEqual(cfg.bankroll_usd, 4500.0)
        self.assertFalse(cfg.auto_start)
        self.assertEqual(cfg.trading_mode, "paper")

    def test_a_row_is_copied_only_when_its_own_wallet_matches(self) -> None:
        book = CopyBook()
        cfg = _cfg()
        foreign = _buy("0xsame", wallet="0xsomeoneelse")
        self.assertFalse(is_target_wallet(foreign, DEFAULT_WALLET))
        self.assertIsNone(book.observe(foreign, now=1_000_050, cfg=cfg))
        # The counterparty row must not consume the hash.
        real = _buy("0xsame")
        job = book.observe(real, now=1_000_051, cfg=cfg)
        self.assertIsNotNone(job)
        self.assertIsNone(book.observe(real, now=1_000_052, cfg=cfg))
        self.assertEqual(len(book.jobs), 1)

    def test_empty_asset_allowlist_fails_closed_to_btc(self) -> None:
        cfg = _cfg(enabled_assets=[])
        book = CopyBook()
        btc = book.observe(_buy("0xempty-btc"), now=1_000_050, cfg=cfg)
        eth = book.observe(
            _buy("0xempty-eth", slug="eth-updown-5m-1000000"),
            now=1_000_050, cfg=cfg,
        )
        self.assertIsNotNone(btc)
        self.assertIsNone(eth)

    def test_asset_allowlist_filters_new_exposure_but_allows_closing_events(self) -> None:
        book = CopyBook()
        cfg = _cfg(enabled_assets=["BTC"])

        btc_buy = book.observe(_buy("0xbtc", slug="btc-updown-5m-1000000"),
                               now=1_000_050, cfg=cfg)
        doge_buy = book.observe(_buy("0xdoge-buy", slug="doge-updown-5m-1000000"),
                                now=1_000_050, cfg=cfg)
        doge_sell = book.observe(_buy("0xdoge-sell", side="SELL",
                                      slug="doge-updown-5m-1000000"),
                                 now=1_000_050, cfg=cfg)
        doge_split_row = _buy("0xdoge-split", slug="doge-updown-5m-1000000",
                                  outcome="", size="0")
        doge_split_row["type"] = "SPLIT"
        doge_split_row["side"] = ""
        doge_split = book.observe(doge_split_row, now=1_000_050, cfg=cfg)
        doge_merge_row = _buy("0xdoge-merge", slug="doge-updown-5m-1000000",
                              outcome="", size="12")
        doge_merge_row["type"] = "MERGE"
        doge_merge = book.observe(doge_merge_row, now=1_000_050, cfg=cfg)
        doge_redeem_row = _buy("0xdoge-redeem", slug="doge-updown-5m-1000000",
                               outcome="Up", size="0")
        doge_redeem_row["type"] = "REDEEM"
        doge_redeem = book.observe(doge_redeem_row, now=1_000_050, cfg=cfg)

        self.assertIsNotNone(btc_buy)
        self.assertIsNone(doge_buy)
        self.assertIsNotNone(doge_sell)
        self.assertIsNone(doge_split)
        self.assertIsNotNone(doge_merge)
        self.assertIsNotNone(doge_redeem)

    def test_distinct_fills_in_one_transaction_are_not_collapsed(self) -> None:
        book = CopyBook()
        cfg = _cfg()
        first = _buy("0xmulti", size="10", price="0.40", ts=1_000_101)
        second = _buy("0xmulti", size="20", price="0.41", ts=1_000_102)
        one = book.observe(first, now=1_000_110, cfg=cfg)
        two = book.observe(second, now=1_000_111, cfg=cfg)
        self.assertIsNotNone(one)
        self.assertIsNotNone(two)
        self.assertNotEqual(one.event_id, two.event_id)
        self.assertEqual(len(book.jobs), 2)
        restored = CopyBook.from_dict(book.to_dict())
        self.assertIsNone(restored.observe(first, now=1_000_120, cfg=cfg))
        self.assertIsNone(restored.observe(second, now=1_000_121, cfg=cfg))

    def test_chain_logs_in_same_transaction_have_distinct_event_keys(self) -> None:
        base = _buy("0xonchain")
        first = {**base, "source": "polygon", "contract": "0xexchange", "logIndex": 7}
        second = {**base, "source": "polygon", "contract": "0xexchange", "logIndex": 8}
        other_contract = {**first, "contract": "0xneg-risk"}
        self.assertNotEqual(event_key(first), event_key(second))
        self.assertNotEqual(event_key(first), event_key(other_contract))
        self.assertEqual(event_key(first), event_key({**first, "log_index": "7"}))

    def test_legacy_tx_only_seen_state_is_still_honored(self) -> None:
        book = CopyBook.from_dict({"seen_tx": ["0xlegacy"]})
        self.assertIsNone(book.observe(_buy("0xlegacy"), now=1_000_120, cfg=_cfg()))

    def test_data_api_v2_cursor_parser_preserves_has_more(self) -> None:
        self.assertEqual(
            TradingEngine._page_cursor({
                "pagination": {"next_cursor": "cursor-2", "has_more": True},
            }),
            ("cursor-2", True),
        )
        self.assertEqual(
            TradingEngine._page_cursor({
                "pagination": {"next_cursor": None, "has_more": True},
            }),
            ("", True),
        )
        self.assertEqual(
            TradingEngine._page_cursor({
                "pagination": {"next_cursor": None, "has_more": False},
            }),
            ("", False),
        )

    def test_wallet_address_validation(self) -> None:
        self.assertTrue(is_valid_wallet_address(DEFAULT_WALLET))
        self.assertFalse(is_valid_wallet_address("0x1234"))
        self.assertFalse(is_valid_wallet_address("not-an-address"))

    def test_every_side_and_price_is_eligible(self) -> None:
        book = CopyBook()
        cfg = _cfg()
        cheap = book.observe(_buy("0x1", price="0.04", outcome="Down"), now=1_000_010, cfg=cfg)
        other = book.observe(_buy("0x2", outcome="Up", price="0.96"), now=1_000_020, cfg=cfg)
        sell = book.observe(_buy("0x3", side="SELL", outcome="Down", price="0.40"), now=1_000_030, cfg=cfg)
        fourth = book.observe(_buy("0x4", outcome="Down"), now=1_000_040, cfg=cfg)
        self.assertTrue(all(job is not None for job in (cheap, other, sell, fourth)))
        self.assertEqual(len(book.jobs), 4)

    def test_detected_fill_is_due_immediately_even_with_legacy_delay_setting(self) -> None:
        book = CopyBook()
        cfg = _cfg(copy_delay_s=1)
        job = book.observe(_buy("0xabc"), now=5_000, cfg=cfg)
        self.assertEqual(job.execute_at, 5_000)
        self.assertEqual(book.due(5_000), [job])

    def test_copy_ledger_records_detection_execution_and_total_latency(self) -> None:
        cfg = _cfg()
        engine = TradingEngine(cfg)
        job = engine.copy.observe(_buy("0xlatency", ts=1_000), now=1_005, cfg=cfg)
        asyncio.run(engine._record_copy(
            job, 1_012, Decimal("0.1"), status="SKIPPED", reason="test",
            scaled=Decimal("0"), carry=Decimal("0"),
        ))
        row = engine.ledger.copies("paper")[0]
        self.assertEqual(row["lag_s"], 5.0)
        self.assertEqual(row["execution_at"], 1_012.0)
        self.assertEqual(row["execution_lag_s"], 7.0)
        self.assertEqual(row["total_lag_s"], 12.0)



class ScaleAndBookTests(unittest.TestCase):
    def test_carry_tracks_the_scale_without_rounding_up(self) -> None:
        traded, carry = scale_size(Decimal("17.99"), Decimal("0.1"), Decimal("0"), Decimal("1"))
        self.assertEqual(traded, Decimal("1.79"))
        self.assertEqual(carry, Decimal("0.009"))
        traded2, carry2 = scale_size(Decimal("3"), Decimal("0.1"), carry, Decimal("1"))
        # 0.3 + 0.009 = 0.309, still under the minimum, so the whole amount waits.
        self.assertEqual(traded2, Decimal("0"))
        self.assertEqual(carry2, Decimal("0.309"))
        traded3, carry3 = scale_size(Decimal("20"), Decimal("0.1"), carry2, Decimal("1"))
        self.assertEqual(traded3, Decimal("2.30"))
        self.assertEqual(carry3, Decimal("0.009"))
        self.assertEqual(traded + traded2 + traded3 + carry3, Decimal("17.99") * Decimal("0.1") + Decimal("3") * Decimal("0.1") + Decimal("2"))

    def test_slip_boundaries_and_a_partial_book(self) -> None:
        slip = Decimal("0.03")
        on_the_line, why = walk_book(
            "BUY", [], [{"price": "0.73", "size": "10"}], Decimal("10"), Decimal("0.70"), slip,
        )
        self.assertEqual(why, "")
        self.assertEqual(on_the_line, [(Decimal("0.73"), Decimal("10"))])
        past, reason = walk_book(
            "BUY", [], [{"price": "0.74", "size": "10"}], Decimal("10"), Decimal("0.70"), slip,
        )
        self.assertIsNone(past)
        self.assertEqual(reason, "book worse than slip")
        capped, _ = walk_book(
            "BUY", [], [{"price": "0.99", "size": "2"}], Decimal("2"), Decimal("0.98"), slip,
        )
        self.assertEqual(capped, [(Decimal("0.99"), Decimal("2"))])
        over_cap, reason = walk_book(
            "BUY", [], [{"price": "0.991", "size": "2"}], Decimal("2"), Decimal("0.98"), slip,
        )
        self.assertIsNone(over_cap)
        bid_line, _ = walk_book(
            "SELL", [{"price": "0.37", "size": "5"}], [], Decimal("5"), Decimal("0.40"), slip,
        )
        self.assertEqual(bid_line, [(Decimal("0.37"), Decimal("5"))])
        under, reason = walk_book(
            "SELL", [{"price": "0.36", "size": "5"}], [], Decimal("5"), Decimal("0.40"), slip,
        )
        self.assertIsNone(under)
        self.assertEqual(reason, "book worse than slip")
        floor, _ = walk_book(
            "SELL", [{"price": "0.01", "size": "1"}], [], Decimal("1"), Decimal("0.02"), slip,
        )
        self.assertEqual(floor, [(Decimal("0.01"), Decimal("1"))])
        partial, why = walk_book(
            "BUY", [], [{"price": "0.70", "size": "4"}, {"price": "0.74", "size": "50"}],
            Decimal("10"), Decimal("0.70"), slip,
        )
        self.assertEqual(why, "partial")
        self.assertEqual(partial, [(Decimal("0.70"), Decimal("4"))])

    def test_fee_is_rate_times_price_times_one_minus_price(self) -> None:
        fee = fee_for_lifts([(Decimal("0.60"), Decimal("10"))], Decimal("0.05"), Decimal("1"))
        self.assertEqual(fee, Decimal("0.12000"))
        self.assertEqual(fee, taker_fee_usdc(10, Decimal("0.60"), Decimal("0.05"), 1))

    def test_merge_pays_a_dollar_per_pair_with_no_fee(self) -> None:
        port = Portfolio(initial_cash=Decimal("100"), cash=Decimal("100"))
        port.buy_fill(
            slug="w", condition_id="c", asset="BTC", timeframe="5m",
            outcome="Up", shares=Decimal("4"), price=Decimal("0.40"), fee=Decimal("0"),
        )
        port.buy_fill(
            slug="w", condition_id="c", asset="BTC", timeframe="5m",
            outcome="Down", shares=Decimal("4"), price=Decimal("0.40"), fee=Decimal("0"),
        )
        cash_before = port.cash
        pnl = port.merge("w", Decimal("4"))
        self.assertEqual(port.cash - cash_before, Decimal("4"))
        self.assertEqual(pnl, Decimal("4") - Decimal("1.6") - Decimal("1.6"))
        self.assertEqual(port.fees_paid, Decimal("0"))
        shadow = ShadowBook()
        shadow.buy("w", "Up", Decimal("4"), Decimal("0.40"))
        shadow.buy("w", "Down", Decimal("4"), Decimal("0.40"))
        self.assertEqual(shadow.merge("w", Decimal("4")), pnl)


class ExecuteTests(unittest.TestCase):
    def test_exact_mode_never_carries_one_wallet_fill_into_the_next(self) -> None:
        cfg = _cfg(copy_size_mode="exact")
        engine = TradingEngine(cfg)
        first = engine.copy.observe(_buy("0xsmall-1", size="0.60"), now=1_000_050, cfg=cfg)
        second = engine.copy.observe(_buy("0xsmall-2", size="0.60"), now=1_000_051, cfg=cfg)
        third = engine.copy.observe(_buy("0xlarge-3", size="2.40"), now=1_000_052, cfg=cfg)

        first_size, first_carry = engine._size_once(first, Decimal("1"), "tok-Up|BUY", Decimal("1"))
        second_size, second_carry = engine._size_once(second, Decimal("1"), "tok-Up|BUY", Decimal("1"))
        third_size, third_carry = engine._size_once(third, Decimal("1"), "tok-Up|BUY", Decimal("1"))

        self.assertEqual((first_size, first_carry), (Decimal("0"), Decimal("0")))
        self.assertEqual((second_size, second_carry), (Decimal("0"), Decimal("0")))
        self.assertEqual((third_size, third_carry), (Decimal("2.40"), Decimal("0")))
        self.assertEqual(engine.copy.carry_of("tok-Up|BUY"), Decimal("0"))
        # Re-reading an event must return its original sizing, not consume state.
        self.assertEqual(
            engine._size_once(third, Decimal("1"), "tok-Up|BUY", Decimal("1")),
            (Decimal("2.40"), Decimal("0")),
        )

    def test_exact_mode_replaces_legacy_aggregate_sizing(self) -> None:
        cfg = _cfg(copy_size_mode="exact")
        engine = TradingEngine(cfg)
        job = engine.copy.observe(_buy("0xlegacy-sized", size="1.02"), now=1_000_050, cfg=cfg)
        engine.copy.sized[job.event_id] = ["5.10", "0.00"]
        engine.copy.set_carry("tok-Up|BUY", Decimal("4.08"))

        desired, carry = engine._size_once(job, Decimal("1"), "tok-Up|BUY", Decimal("1"))

        self.assertEqual(desired, Decimal("1.02"))
        self.assertEqual(carry, Decimal("0"))
        self.assertEqual(engine.copy.carry_of("tok-Up|BUY"), Decimal("0"))

    def test_adaptive_mode_scales_source_quantity_and_exact_remains_selectable(self) -> None:
        cfg = _cfg(copy_size_mode="adaptive", copy_scale_auto=True)
        engine = TradingEngine(cfg)
        job = engine.copy.observe(_buy("0xadaptive-size", size="50"), now=1_000_050, cfg=cfg)

        desired, carry = engine._size_once(job, Decimal("0.10"), "tok-Up|BUY", Decimal("1"))

        self.assertEqual(desired, Decimal("5.00"))
        self.assertEqual(carry, Decimal("0.00"))
        self.assertEqual(BotConfig().copy_size_mode, "adaptive")

    def test_adaptive_carry_never_crosses_independent_transactions(self) -> None:
        cfg = _cfg(copy_size_mode="adaptive")
        engine = TradingEngine(cfg)
        first = engine.copy.observe(_buy("0xsource-a", size="30"), now=1_000_050, cfg=cfg)
        second = engine.copy.observe(_buy("0xsource-b", size="30", ts=1_000_101), now=1_000_051, cfg=cfg)

        first_key = engine._copy_size_key(first, Decimal("0.10"))
        second_key = engine._copy_size_key(second, Decimal("0.10"))
        first_size, first_carry = engine._size_once(first, Decimal("0.10"), first_key, Decimal("5"))
        second_size, second_carry = engine._size_once(second, Decimal("0.10"), second_key, Decimal("5"))

        self.assertNotEqual(first_key, second_key)
        self.assertEqual((first_size, first_carry), (Decimal("0"), Decimal("3.00")))
        self.assertEqual((second_size, second_carry), (Decimal("0"), Decimal("3.00")))

    def test_adaptive_sizing_recomputes_legacy_unscoped_cache(self) -> None:
        cfg = _cfg(copy_size_mode="adaptive")
        engine = TradingEngine(cfg)
        job = engine.copy.observe(_buy("0xlegacy-carry", size="30"), now=1_000_050, cfg=cfg)
        engine.copy.sized[job.event_id] = ["6.00", "0.00"]

        key = engine._copy_size_key(job, Decimal("0.10"))
        desired, carry = engine._size_once(job, Decimal("0.10"), key, Decimal("5"))

        self.assertEqual((desired, carry), (Decimal("0"), Decimal("3.00")))
        self.assertEqual(engine.copy.sized[job.event_id][2], key)

    def test_adaptive_carry_never_crosses_distinct_fills_in_same_transaction(self) -> None:
        cfg = _cfg(copy_size_mode="adaptive")
        engine = TradingEngine(cfg)
        first = engine.copy.observe(_buy("0xsame-source", size="30"), now=1_000_050, cfg=cfg)
        second = engine.copy.observe(_buy("0xsame-source", size="30", ts=1_000_101), now=1_000_051, cfg=cfg)

        first_key = engine._copy_size_key(first, Decimal("0.10"))
        second_key = engine._copy_size_key(second, Decimal("0.10"))
        first_size, first_carry = engine._size_once(first, Decimal("0.10"), first_key, Decimal("5"))
        second_size, second_carry = engine._size_once(second, Decimal("0.10"), second_key, Decimal("5"))

        self.assertNotEqual(first_key, second_key)
        self.assertEqual((first_size, first_carry), (Decimal("0"), Decimal("3.00")))
        self.assertEqual((second_size, second_carry), (Decimal("0"), Decimal("3.00")))

    def test_exact_mode_preserves_six_decimal_wallet_share_quantity(self) -> None:
        cfg = _cfg(copy_size_mode="exact")
        engine = TradingEngine(cfg)
        job = engine.copy.observe(_buy("0xfractional", size="5.084746"), now=1_000_050, cfg=cfg)
        desired, carry = engine._size_once(job, Decimal("1"), "tok-Up|BUY", Decimal("5"))
        self.assertEqual(desired, Decimal("5.084746"))
        self.assertEqual(carry, Decimal("0"))

    def test_stale_marks_make_aggregate_valuation_unavailable(self) -> None:
        cfg = _cfg(copy_size_mode="exact")
        engine = TradingEngine(cfg)
        window = self._window(engine)
        engine.portfolio.buy_fill(
            slug=window.slug, condition_id=window.condition_id, asset="BTC", timeframe="5m",
            outcome="Up", shares=Decimal("2"), price=Decimal("0.40"), fee=Decimal("0"),
        )
        engine._set_mark(window.slug, "Up", Decimal("0.50"))
        engine._clock = lambda: 1_000_082.0  # mark is now 31 seconds old

        snapshot = engine.snapshot()

        self.assertFalse(snapshot["valuation_complete"])
        self.assertIsNone(snapshot["equity"])
        self.assertIsNone(snapshot["unrealized"])
        self.assertIsNone(snapshot["positions"][0]["unrealized"])
        self.assertEqual(snapshot["mark_coverage"]["cached"], 1)

    def test_auto_copy_scale_waits_for_fresh_portfolio_marks(self) -> None:
        cfg = _cfg(copy_size_mode="scale", copy_scale_auto=True)
        engine = TradingEngine(cfg)
        window = self._window(engine)
        engine.portfolio.buy_fill(
            slug=window.slug, condition_id=window.condition_id, asset="BTC", timeframe="5m",
            outcome="Up", shares=Decimal("2"), price=Decimal("0.40"), fee=Decimal("0"),
        )
        engine._set_mark(window.slug, "Up", Decimal("0.50"))
        engine._clock = lambda: 1_000_082.0
        engine._copy_scale_value = Decimal("0.25")
        engine._copy_scale_day = time.strftime("%Y-%m-%d", time.gmtime(1_000_082.0))

        scale = asyncio.run(engine._copy_scale(1_000_082.0))

        self.assertIsNone(scale)

    def test_adaptive_scale_refreshes_after_five_minutes_within_same_day(self) -> None:
        cfg = _cfg(copy_size_mode="adaptive", copy_scale_auto=True)
        engine = TradingEngine(cfg)
        now = 1_800_000_000.0
        engine._copy_scale_value = Decimal("0.25")
        engine._copy_scale_day = time.strftime("%Y-%m-%d", time.gmtime(now))
        engine._copy_scale_updated_at = now - 301.0
        calls = []

        async def wallet_value():
            calls.append(True)
            return Decimal("500")

        engine._wallet_portfolio_value = wallet_value  # type: ignore[method-assign]
        scale = asyncio.run(engine._copy_scale(now))

        self.assertEqual(len(calls), 1)
        self.assertEqual(scale, min(Decimal("1"), engine.portfolio.equity(engine.marks) * Decimal("0.70") / Decimal("500")))
        self.assertEqual(engine._copy_scale_updated_at, now)

    def test_adaptive_ratio_tracks_small_medium_and_large_bankrolls(self) -> None:
        wallet_value = Decimal("10000")
        now = 1_800_000_000.0
        for bankroll in (500, 1500, 5000):
            with self.subTest(bankroll=bankroll):
                cfg = _cfg(
                    bankroll_usd=bankroll,
                    copy_size_mode="adaptive",
                    copy_scale_auto=True,
                )
                engine = TradingEngine(cfg)

                async def target_value():
                    return wallet_value

                engine._wallet_portfolio_value = target_value  # type: ignore[method-assign]
                ratio = asyncio.run(engine._copy_scale(now))

                expected = Decimal(str(bankroll)) * Decimal("0.70") / wallet_value
                self.assertEqual(ratio, expected)
                desired, carry = engine._size_once(
                    engine.copy.observe(
                        _buy(f"0xadaptive-{bankroll}", size="50"),
                        now=1_000_050, cfg=cfg,
                    ),
                    ratio,
                    "tok-Up|BUY",
                    Decimal("1"),
                )
                self.assertEqual(desired, Decimal("50") * expected)
                self.assertEqual(carry, Decimal("0"))

    def test_adaptive_mode_enforces_a_real_thirty_percent_cash_reserve(self) -> None:
        cfg = _cfg(
            bankroll_usd=1000,
            copy_size_mode="adaptive",
            copy_adaptive_utilization=0.70,
        )
        engine = TradingEngine(cfg)
        blocked = engine._copy_block_reason("market", Decimal("701"), Decimal("700"))
        allowed = engine._copy_block_reason("market", Decimal("700"), Decimal("700"))
        self.assertEqual(blocked, "adaptive cash reserve")
        self.assertEqual(allowed, "")

    def test_adaptive_ratio_uses_cash_floor_when_open_marks_are_missing(self) -> None:
        cfg = _cfg(
            bankroll_usd=1000,
            copy_size_mode="adaptive",
            copy_scale_auto=True,
            copy_adaptive_utilization=0.70,
        )
        engine = TradingEngine(cfg)
        engine.portfolio.import_open_position(
            slug="btc-updown-5m-1000000",
            condition_id="condition-1",
            asset="BTC",
            timeframe="5m",
            outcome="Up",
            shares=Decimal("10"),
            current_value=Decimal("100"),
        )
        self.assertEqual(engine.portfolio.cash, Decimal("900"))
        # No mark is available for the imported lot. Sizing must use only
        # known cash (not an entry-price fallback and not a hard stop).
        async def target_value():
            return Decimal("2000")

        engine._wallet_portfolio_value = target_value  # type: ignore[method-assign]
        now = 1_800_000_000.0
        scale = asyncio.run(engine._copy_scale(now))
        self.assertEqual(scale, Decimal("0.315"))
        self.assertEqual(engine._conservative_sizing_equity(now), Decimal("900"))

    def test_adaptive_ratio_fails_closed_and_rate_limits_failed_refresh(self) -> None:
        cfg = _cfg(copy_size_mode="adaptive", copy_scale_auto=True)
        engine = TradingEngine(cfg)
        now = 1_800_000_000.0
        engine._copy_scale_value = Decimal("0.25")
        engine._copy_scale_day = time.strftime("%Y-%m-%d", time.gmtime(now))
        engine._copy_scale_updated_at = now - 301.0
        calls = []

        async def unavailable():
            calls.append(True)
            return None

        engine._wallet_portfolio_value = unavailable  # type: ignore[method-assign]
        first = asyncio.run(engine._copy_scale(now))
        second = asyncio.run(engine._copy_scale(now + 1.0))

        self.assertIsNone(first)
        self.assertIsNone(second)
        self.assertEqual(len(calls), 1)

    def _window(self, engine: TradingEngine) -> Window:
        window = Window(
            slug="btc-updown-5m-1000000", asset="BTC", timeframe="5m", condition_id="cond",
            tokens={"Up": "tok-Up", "Down": "tok-Down"}, start_ts=1_000_000, end_ts=1_000_300,
            tick=Decimal("0.01"), min_shares=Decimal("1"),
            fee_rate=Decimal("0.05"), fee_exponent=Decimal("1"),
        )
        engine.windows[window.slug] = window
        # This suite uses synthetic timestamps (window 1_000_000–1_000_300).
        # Freeze the engine clock so "market closed" compares like with like.
        engine._clock = lambda: 1_000_051.0
        return window

    def test_adaptive_redeem_scale_drift_is_fully_settled_on_official_result(self) -> None:
        cfg = _cfg(copy_size_mode="adaptive", copy_scale_auto=True)
        engine = TradingEngine(cfg)
        window = self._window(engine)
        window.end_ts = 1_000_000
        window.marks_at = 1_000_051
        engine._clock = lambda: 1_000_051.0
        engine._session = object()  # type: ignore[assignment]
        engine.portfolio.buy_fill(
            slug=window.slug, condition_id=window.condition_id, asset="BTC", timeframe="5m",
            outcome="Up", shares=Decimal("5"), price=Decimal("0.40"), fee=Decimal("0"),
        )

        # The copier bought 5 shares at the original 10% scale. The wallet
        # later redeems 50 shares after the adaptive ratio has fallen to 5%.
        row = _buy("0xadaptive-redeem-drift", outcome="Up", size="50")
        row.update({"type": "REDEEM", "usdc_size": "50", "condition_id": window.condition_id})
        job = engine.copy.observe(row, now=1_000_050, cfg=cfg)
        asyncio.run(engine._mirror_redeem(job, 1_000_051, Decimal("0.05"), window))

        self.assertEqual(engine._held_shares(window.slug, "Up"), Decimal("2.5"))
        self.assertEqual(engine.portfolio.cash, Decimal("1000.5"))

        async def official_winner(_window):
            return "Up"

        engine._official_winner = official_winner  # type: ignore[method-assign]
        asyncio.run(engine._copy_window_maintenance(window))

        # Official settlement redeems the remaining copied shares exactly once.
        self.assertEqual(engine._held_shares(window.slug, "Up"), Decimal("0"))
        self.assertEqual(engine.portfolio.cash, Decimal("1003.00"))
        self.assertEqual(engine.portfolio.realized, Decimal("3.00"))
        self.assertTrue(window.resolved)
        self.assertTrue(window.reported)
        cash_after_settlement = engine.portfolio.cash
        asyncio.run(engine._copy_window_maintenance(window))
        self.assertEqual(engine.portfolio.cash, cash_after_settlement)

    def test_a_due_copy_lifts_only_asks_at_or_below_the_wallet(self) -> None:
        cfg = _cfg(copy_scale=0.1, bankroll_usd=100)
        engine = TradingEngine(cfg)
        window = self._window(engine)
        job = engine.copy.observe(_buy("0xfill", size="100", price="0.70"), now=1_000_050, cfg=cfg)

        async def book(_token: str):
            return [], [{"price": "0.74", "size": "50"}, {"price": "0.70", "size": "4"}]

        engine._book = book  # type: ignore[method-assign]
        asyncio.run(engine._execute_copy(job, 1_000_051))
        lot = engine.portfolio.markets[window.slug].lot("Up")
        self.assertEqual(lot.shares, Decimal("4"))
        self.assertEqual(lot.fees, taker_fee_usdc(Decimal("4"), Decimal("0.70"), Decimal("0.05"), 1))
        row = engine.ledger.copies("paper")[0]
        self.assertEqual(row["status"], "PARTIAL")
        self.assertEqual(row["tx"], "0xfill")
        self.assertEqual(row["wallet_tx"] if "wallet_tx" in row else row["tx"], "0xfill")
        self.assertIn("book shorter", row["reason"])
        # The 6 shares the book did not offer are not added to the next trade.
        self.assertEqual(engine.copy.carry_of("tok-Up|BUY"), Decimal("0"))
        report = engine.copies_report()
        self.assertEqual(report["slip"], "0.03")
        self.assertEqual(report["copies"][0]["wallet_tx"], "0xfill")

    def test_missing_token_does_not_consume_size_carry_but_keeps_wallet_shadow(self) -> None:
        cfg = _cfg(copy_scale=0.1)
        engine = TradingEngine(cfg)
        window = self._window(engine)
        row = _buy("0xmissing-token", size="100")
        row.pop("token_id")
        job = engine.copy.observe(row, now=1_000_050, cfg=cfg)
        self.assertIsNotNone(job)
        job.token_id = ""
        asyncio.run(engine._execute_copy(job, 1_000_051))
        self.assertTrue(job.done)
        self.assertEqual(engine.copy.carry, {})
        self.assertEqual(engine.copy.sized, {})
        self.assertEqual(engine.copy.shadow.lots[window.slug]["Up"][0], "10.0")
        self.assertTrue(engine.copy.was_shadowed(job.event_id))
        recorded = engine.ledger.copies("paper")[0]
        self.assertEqual(recorded["status"], "SKIPPED")
        self.assertEqual(recorded["reason"], "missing token")

    def test_paused_event_still_updates_shadow_accounting(self) -> None:
        cfg = _cfg(copy_size_mode="exact")
        engine = TradingEngine(cfg)
        window = self._window(engine)
        job = engine.copy.observe(_buy("0xpaused-shadow", size="100"), now=1_000_050, cfg=cfg)
        asyncio.run(engine._skip_copy(job, "paused", 1_000_051))
        self.assertEqual(engine.copy.shadow.lots[window.slug]["Up"][0], "100")
        self.assertTrue(engine.copy.was_shadowed(job.event_id))

    def test_missing_order_book_is_recorded_as_terminal_skip(self) -> None:
        cfg = _cfg(copy_size_mode="exact")
        engine = TradingEngine(cfg)
        self._window(engine)
        job = engine.copy.observe(_buy("0xbook-404", size="10"), now=1_000_050, cfg=cfg)
        engine._cached_book = lambda _token: ([], [])  # type: ignore[method-assign]

        async def missing(_token: str):
            raise OrderBookNotFound("order book HTTP 404")

        engine._book_for = missing  # type: ignore[method-assign]
        asyncio.run(engine._execute_copy(job, 1_000_051))
        self.assertTrue(job.done)
        row = engine.ledger.copies("paper")[0]
        self.assertEqual(row["status"], "SKIPPED")
        self.assertEqual(row["reason"], "order book HTTP 404")

    def test_paused_losing_redeem_still_closes_shadow_lot_once(self) -> None:
        cfg = _cfg(copy_size_mode="exact")
        engine = TradingEngine(cfg)
        window = self._window(engine)
        engine.copy.shadow.buy(window.slug, "Down", Decimal("12"), Decimal("0.70"))
        row = _buy("0xpaused-redeem", outcome="Down", size="12")
        row["type"] = "REDEEM"
        row["usdc_size"] = "0"
        job = engine.copy.observe(row, now=1_000_050, cfg=cfg)
        asyncio.run(engine._skip_copy(job, "paused", 1_000_051))
        self.assertEqual([Decimal(v) for v in engine.copy.shadow.lots[window.slug]["Down"]], [Decimal("0"), Decimal("0")])
        self.assertEqual(Decimal(engine.copy.shadow.realized[window.slug]), Decimal("-8.40"))
        self.assertTrue(engine.copy.was_shadowed(job.event_id))

    def test_copy_fee_uses_the_market_fee_schedule(self) -> None:
        cfg = _cfg(copy_scale=0.1, bankroll_usd=100)
        engine = TradingEngine(cfg)
        window = self._window(engine)
        window.fee_rate = Decimal("0.01")
        job = engine.copy.observe(_buy("0xmarketfee", size="100", price="0.70"), now=1_000_050, cfg=cfg)

        async def book(_token: str):
            return [], [{"price": "0.70", "size": "10"}]

        engine._book = book  # type: ignore[method-assign]
        asyncio.run(engine._execute_copy(job, 1_000_051))
        lot = engine.portfolio.markets[window.slug].lot("Up")
        self.assertEqual(lot.fees, taker_fee_usdc(Decimal("10"), Decimal("0.70"), Decimal("0.01"), 1))

    def test_exact_merge_skips_without_mutating_when_any_outcome_is_short(self) -> None:
        cfg = _cfg(copy_size_mode="exact", min_merge_shares=0.1)
        engine = TradingEngine(cfg)
        window = self._window(engine)
        for outcome, shares in (("Up", "10"), ("Down", "9.99")):
            engine.portfolio.buy_fill(
                slug=window.slug, condition_id=window.condition_id, asset="BTC", timeframe="5m",
                outcome=outcome, shares=Decimal(shares), price=Decimal("0.40"), fee=Decimal("0"),
            )
        before_cash = engine.portfolio.cash
        row = {
            "transaction_hash": "0xpartialmerge", "proxy_wallet": DEFAULT_WALLET,
            "type": "MERGE", "slug": window.slug, "size": "10",
            "timestamp": 1_000_100, "condition_id": window.condition_id,
        }
        job = engine.copy.observe(row, now=1_000_110, cfg=cfg)
        asyncio.run(engine._execute_copy(job, 1_000_111))
        recorded = engine.ledger.copies("paper")[0]
        self.assertEqual(recorded["status"], "SKIPPED")
        self.assertEqual(recorded["reason"], "insufficient inventory in every outcome for exact merge")
        self.assertEqual(engine._held_shares(window.slug, "Up"), Decimal("10"))
        self.assertEqual(engine._held_shares(window.slug, "Down"), Decimal("9.99"))
        self.assertEqual(engine.portfolio.cash, before_cash)
        self.assertFalse(engine.copy.was_applied(job.event_id))

    def test_exact_merge_preserves_all_six_wallet_decimals(self) -> None:
        cfg = _cfg(copy_size_mode="exact", min_merge_shares=1.0)
        engine = TradingEngine(cfg)
        window = self._window(engine)
        qty = Decimal("5.084746")
        for outcome in ("Up", "Down"):
            engine.portfolio.buy_fill(
                slug=window.slug, condition_id=window.condition_id, asset="BTC", timeframe="5m",
                outcome=outcome, shares=qty, price=Decimal("0.40"), fee=Decimal("0"),
            )
        row = {
            "transaction_hash": "0xexact-precise-merge", "proxy_wallet": DEFAULT_WALLET,
            "type": "MERGE", "slug": window.slug, "size": str(qty),
            "timestamp": 1_000_100, "condition_id": window.condition_id,
        }
        job = engine.copy.observe(row, now=1_000_110, cfg=cfg)
        asyncio.run(engine._execute_copy(job, 1_000_111))
        recorded = engine.ledger.copies("paper")[0]
        self.assertEqual(recorded["status"], "FILLED")
        self.assertEqual(Decimal(recorded["our_size"]), qty)
        self.assertEqual(engine.portfolio.markets[window.slug].open_shares(), Decimal("0"))
        self.assertTrue(engine.copy.was_applied(job.event_id))

    def test_exact_merge_uses_the_full_wallet_quantity(self) -> None:
        cfg = _cfg(copy_size_mode="exact", min_merge_shares=0.1)
        engine = TradingEngine(cfg)
        window = self._window(engine)
        for outcome in ("Up", "Down"):
            engine.portfolio.buy_fill(
                slug=window.slug, condition_id=window.condition_id, asset="BTC", timeframe="5m",
                outcome=outcome, shares=Decimal("10"), price=Decimal("0.40"), fee=Decimal("0"),
            )
        row = {
            "transaction_hash": "0xexactmerge", "proxy_wallet": DEFAULT_WALLET,
            "type": "MERGE", "slug": window.slug, "size": "10",
            "timestamp": 1_000_100, "condition_id": window.condition_id,
        }
        job = engine.copy.observe(row, now=1_000_110, cfg=cfg)
        asyncio.run(engine._execute_copy(job, 1_000_111))
        recorded = engine.ledger.copies("paper")[0]
        self.assertEqual(recorded["status"], "FILLED")
        self.assertEqual(Decimal(recorded["our_size"]), Decimal("10"))
        self.assertEqual(engine.portfolio.cash, Decimal("1002.00"))
        self.assertEqual(engine.portfolio.markets[window.slug].open_shares(), Decimal("0"))
        self.assertTrue(engine.copy.was_applied(job.event_id))

    def test_exact_redeem_skips_without_mutating_when_inventory_is_short(self) -> None:
        cfg = _cfg(copy_size_mode="exact")
        engine = TradingEngine(cfg)
        window = self._window(engine)
        engine.portfolio.buy_fill(
            slug=window.slug, condition_id=window.condition_id, asset="BTC", timeframe="5m",
            outcome="Up", shares=Decimal("9.99"), price=Decimal("0.40"), fee=Decimal("0"),
        )
        before_cash = engine.portfolio.cash
        row = _buy("0xshort-redeem", outcome="Up", size="10")
        row.update({"type": "REDEEM", "usdc_size": "10", "condition_id": window.condition_id})
        job = engine.copy.observe(row, now=1_000_050, cfg=cfg)
        asyncio.run(engine._execute_copy(job, 1_000_051))
        recorded = engine.ledger.copies("paper")[0]
        self.assertEqual(recorded["status"], "SKIPPED")
        self.assertEqual(recorded["reason"], "insufficient inventory for exact redeem")
        self.assertEqual(engine._held_shares(window.slug, "Up"), Decimal("9.99"))
        self.assertEqual(engine.portfolio.cash, before_cash)
        self.assertFalse(engine.copy.was_applied(job.event_id))

    def test_losing_redeem_does_not_record_an_unknown_winner(self) -> None:
        cfg = _cfg(copy_size_mode="exact")
        engine = TradingEngine(cfg)
        window = self._window(engine)
        engine.portfolio.buy_fill(
            slug=window.slug, condition_id=window.condition_id, asset="BTC", timeframe="5m",
            outcome="Down", shares=Decimal("10"), price=Decimal("0.40"), fee=Decimal("0"),
        )
        row = _buy("0xlosing-redeem-no-winner", outcome="Down", size="10")
        row.update({"type": "REDEEM", "usdc_size": "0", "condition_id": window.condition_id})
        job = engine.copy.observe(row, now=1_000_050, cfg=cfg)

        asyncio.run(engine._execute_copy(job, 1_000_051))

        self.assertTrue(job.done)
        self.assertEqual(engine.ledger.recent_resolutions("paper"), [])
        self.assertFalse(window.resolved)

    def test_exact_redeem_preserves_all_six_wallet_decimals(self) -> None:
        cfg = _cfg(copy_size_mode="exact")
        engine = TradingEngine(cfg)
        window = self._window(engine)
        qty = Decimal("5.084746")
        engine.portfolio.buy_fill(
            slug=window.slug, condition_id=window.condition_id, asset="BTC", timeframe="5m",
            outcome="Up", shares=qty, price=Decimal("0.40"), fee=Decimal("0"),
        )
        row = _buy("0xexact-precise-redeem", outcome="Up", size=str(qty))
        row.update({"type": "REDEEM", "usdc_size": str(qty), "condition_id": window.condition_id})
        job = engine.copy.observe(row, now=1_000_050, cfg=cfg)
        asyncio.run(engine._execute_copy(job, 1_000_051))
        recorded = engine.ledger.copies("paper")[0]
        self.assertEqual(recorded["status"], "FILLED")
        self.assertEqual(Decimal(recorded["our_size"]), qty)
        self.assertEqual(engine.portfolio.markets[window.slug].open_shares(), Decimal("0"))
        self.assertTrue(engine.copy.was_applied(job.event_id))

    def test_exact_redeem_burns_the_full_wallet_quantity(self) -> None:
        cfg = _cfg(copy_size_mode="exact")
        engine = TradingEngine(cfg)
        window = self._window(engine)
        engine.portfolio.buy_fill(
            slug=window.slug, condition_id=window.condition_id, asset="BTC", timeframe="5m",
            outcome="Up", shares=Decimal("10"), price=Decimal("0.40"), fee=Decimal("0"),
        )
        row = _buy("0xexact-redeem", outcome="Up", size="10")
        row.update({"type": "REDEEM", "usdc_size": "10", "condition_id": window.condition_id})
        job = engine.copy.observe(row, now=1_000_050, cfg=cfg)
        asyncio.run(engine._execute_copy(job, 1_000_051))
        recorded = engine.ledger.copies("paper")[0]
        self.assertEqual(recorded["status"], "FILLED")
        self.assertEqual(Decimal(recorded["our_size"]), Decimal("10"))
        self.assertEqual(engine.portfolio.markets[window.slug].open_shares(), Decimal("0"))
        self.assertEqual(engine.portfolio.cash, Decimal("1006.00"))
        self.assertTrue(engine.copy.was_applied(job.event_id))

    def test_sell_rechecks_inventory_after_book_fetch_races_with_merge(self) -> None:
        cfg = _cfg(copy_scale=0.1, min_merge_shares=0.1)
        engine = TradingEngine(cfg)
        window = self._window(engine)
        for outcome in ("Up", "Down"):
            engine.portfolio.buy_fill(
                slug=window.slug, condition_id=window.condition_id, asset="BTC", timeframe="5m",
                outcome=outcome, shares=Decimal("10"), price=Decimal("0.40"), fee=Decimal("0"),
            )
        job = engine.copy.observe(
            _buy("0xsell-race", side="SELL", size="100"), now=1_000_051, cfg=cfg,
        )

        async def book(_token: str):
            # Simulate the market loop merging the inventory while the copy
            # worker is awaiting the network book response.
            engine.portfolio.merge(window.slug, Decimal("10"))
            return [{"price": "0.70", "size": "10"}], []

        engine._book = book  # type: ignore[method-assign]
        asyncio.run(engine._execute_copy(job, 1_000_052))
        row = engine.ledger.copies("paper")[0]
        self.assertEqual(row["status"], "SKIPPED")
        self.assertEqual(row["reason"], "no inventory")
        self.assertEqual(engine.portfolio.markets[window.slug].open_shares(), Decimal("0"))

    def test_exact_sell_skips_if_inventory_shrinks_during_book_fetch(self) -> None:
        cfg = _cfg(copy_size_mode="exact")
        engine = TradingEngine(cfg)
        window = self._window(engine)
        for outcome in ("Up", "Down"):
            engine.portfolio.buy_fill(
                slug=window.slug, condition_id=window.condition_id, asset="BTC", timeframe="5m",
                outcome=outcome, shares=Decimal("10"), price=Decimal("0.40"), fee=Decimal("0"),
            )
        job = engine.copy.observe(
            _buy("0xexact-sell-race", side="SELL", size="10"), now=1_000_051, cfg=cfg,
        )

        async def book(_token: str):
            engine.portfolio.merge(window.slug, Decimal("0.01"))
            return [{"price": "0.70", "size": "10"}], []

        engine._book = book  # type: ignore[method-assign]
        asyncio.run(engine._execute_copy(job, 1_000_052))
        row = engine.ledger.copies("paper")[0]
        self.assertEqual(row["status"], "SKIPPED")
        self.assertEqual(row["reason"], "insufficient inventory for exact copy after book refresh")
        self.assertEqual(engine._held_shares(window.slug, "Up"), Decimal("9.99"))

    def test_auto_scale_value_lookup_uses_backoff_after_failure(self) -> None:
        from unittest.mock import AsyncMock

        engine = TradingEngine(_cfg(copy_scale_auto=True, copy_size_mode="scale"))
        lookup = AsyncMock(return_value=None)
        engine._wallet_portfolio_value = lookup  # type: ignore[method-assign]
        now = time.time()
        self.assertIsNone(asyncio.run(engine._copy_scale(now)))
        self.assertIsNone(asyncio.run(engine._copy_scale(now)))
        lookup.assert_awaited_once()

    def test_auto_scale_api_failure_keeps_copy_event_pending(self) -> None:
        from unittest.mock import AsyncMock

        cfg = _cfg(copy_scale_auto=True, copy_size_mode="scale")
        engine = TradingEngine(cfg)
        self._window(engine)
        job = engine.copy.observe(_buy("0xscale-outage"), now=1_000_051, cfg=cfg)
        engine._copy_scale = AsyncMock(return_value=None)  # type: ignore[method-assign]
        asyncio.run(engine._execute_copy(job, 1_000_052))
        self.assertFalse(job.done)
        self.assertEqual(engine.ledger.copies("paper"), [])

    def test_split_obeys_total_exposure_cap(self) -> None:
        cfg = _cfg(
            copy_scale=1, copy_exposure_cap_usd=1,
            max_total_exposure_usd=1, max_window_risk_usd=1000,
        )
        engine = TradingEngine(cfg)
        self._window(engine)
        row = _buy("0xsplit-cap", size="10")
        row["type"] = "SPLIT"
        job = engine.copy.observe(row, now=1_000_051, cfg=cfg)
        asyncio.run(engine._execute_copy(job, 1_000_052))
        recorded = engine.ledger.copies("paper")[0]
        # A split above the cap is reduced to the largest size that fits.
        self.assertEqual(recorded["status"], "PARTIAL")
        self.assertEqual(recorded["reason"], "capped by exposure cap")
        self.assertLessEqual(engine.portfolio.exposure_cost(), Decimal("1"))

    def test_copy_is_rejected_if_market_closes_during_book_request(self) -> None:
        cfg = _cfg(copy_scale=0.1, bankroll_usd=100)
        engine = TradingEngine(cfg)
        window = self._window(engine)
        job = engine.copy.observe(_buy("0xclose-during-book", size="100"), now=1_000_050, cfg=cfg)

        async def book(_token: str):
            # Simulate a slow book request returning after the market closes.
            # Well past the late-fill grace window.
            window.end_ts = engine._clock() - 30
            return [], [{"price": "0.70", "size": "10"}]

        engine._book = book  # type: ignore[method-assign]
        asyncio.run(engine._execute_copy(job, 1_000_051))
        self.assertEqual(engine.portfolio.exposure_cost(), Decimal("0"))
        row = engine.ledger.copies("paper")[0]
        self.assertEqual(row["status"], "SKIPPED")
        self.assertEqual(row["reason"], "market closed")

    def test_a_worse_book_is_skipped_and_recorded(self) -> None:
        cfg = _cfg(copy_scale=1, max_window_risk_usd=10000, max_total_exposure_usd=10000)
        engine = TradingEngine(cfg)
        self._window(engine)
        job = engine.copy.observe(_buy("0xbad", size="2", price="0.40"), now=1_000_050, cfg=cfg)

        async def book(_token: str):
            return [{"price": "0.20", "size": "10"}], [{"price": "0.55", "size": "10"}]

        engine._book = book  # type: ignore[method-assign]
        asyncio.run(engine._execute_copy(job, 1_000_051))
        book = engine.portfolio.markets.get("btc-updown-5m-1000000")
        self.assertTrue(book is None or book.open_shares() == 0)
        row = engine.ledger.copies("paper")[0]
        self.assertEqual(row["status"], "SKIPPED")
        self.assertEqual(row["reason"], "book worse than slip")

    def test_exposure_cap_is_a_recorded_skip(self) -> None:
        cfg = _cfg(
            copy_scale=1, copy_exposure_cap_usd=1,
            max_total_exposure_usd=1, max_window_risk_usd=1000,
        )
        engine = TradingEngine(cfg)
        self._window(engine)
        job = engine.copy.observe(_buy("0xbig", size="10", price="0.50"), now=1_000_050, cfg=cfg)

        async def book(_token: str):
            return [], [{"price": "0.50", "size": "10"}]

        engine._book = book  # type: ignore[method-assign]
        asyncio.run(engine._execute_copy(job, 1_000_051))
        row = engine.ledger.copies("paper")[0]
        # $1 cap at 0.50: reduced instead of dropped. The taker fee counts
        # against the cap, so 2 shares ($1.035 with fee) do not fit; 1.95 do.
        self.assertEqual(row["status"], "PARTIAL")
        self.assertEqual(row["reason"], "capped by exposure cap")
        self.assertEqual(Decimal(row["our_size"]), Decimal("1.95"))
        self.assertLessEqual(engine.portfolio.exposure_cost(), Decimal("1"))
        report = engine.copies_report()
        self.assertEqual(len(report["copies"]), 1)
        self.assertIn("shadow_pnl", report)

    def test_unset_scale_is_seven_percent(self) -> None:
        cfg = BotConfig(
            strategy="copy_wallet",
            copy_size_mode="scale",
            db_path=os.path.join(tempfile.mkdtemp(), "t.db"),
            auto_start=False,
        )
        self.assertEqual(cfg.copy_scale, 0.07)
        self.assertFalse(cfg.copy_scale_auto)
        engine = TradingEngine(cfg)
        scale = asyncio.run(engine._copy_scale(time.time()))
        self.assertEqual(scale, Decimal("0.07"))
        self.assertEqual(engine.snapshot()["copy_scale"], "0.07")
        self.assertEqual(engine.snapshot()["copy_max_slip"], 0.03)

    def test_resume_cannot_override_an_active_daily_loss_halt(self) -> None:
        cfg = _cfg(strategy="maker_ladder", auto_start=True, max_daily_loss_usd=100)
        engine = TradingEngine(cfg)
        engine.portfolio.cash -= Decimal("150")
        engine.pause()
        engine.resume()
        self.assertTrue(engine.paused)
        self.assertTrue(engine.manual_pause)
        self.assertIn("дневной лимит", engine.halt_reason)

    def test_shadow_tracks_wallet_fill_even_when_copy_is_filtered(self) -> None:
        cfg = _cfg(copy_min_price=0.90)
        engine = TradingEngine(cfg)
        self._window(engine)
        job = engine.copy.observe(_buy("0xshadow-filter", size="100"), now=1_000_051, cfg=cfg)
        asyncio.run(engine._execute_copy(job, 1_000_052))
        self.assertTrue(job.done)
        self.assertEqual(engine.copy.shadow.lots[job.slug]["Up"][0], "10.0")
        self.assertTrue(engine.copy.was_shadowed(job.event_id))
        restored = CopyBook.from_dict(engine.copy.to_dict())
        self.assertTrue(restored.was_shadowed(job.event_id))

    def test_shadow_is_not_double_counted_when_copy_job_retries(self) -> None:
        cfg = _cfg(copy_min_price=0.90)
        engine = TradingEngine(cfg)
        self._window(engine)
        job = engine.copy.observe(_buy("0xshadow-once", size="100"), now=1_000_051, cfg=cfg)
        asyncio.run(engine._execute_copy(job, 1_000_052))
        asyncio.run(engine._execute_copy(job, 1_000_053))
        self.assertEqual(engine.copy.shadow.lots[job.slug]["Up"][0], "10.0")

    def test_manual_pause_survives_restart_and_the_daily_reset(self) -> None:
        cfg = _cfg(strategy="maker_ladder", auto_start=True, copy_scale=None)
        engine = TradingEngine(cfg)
        self.assertFalse(engine.paused)
        engine.halt_reason = "дневной лимит −$160"
        engine.pause()
        self.assertTrue(engine.manual_pause)
        restarted = TradingEngine(cfg)
        self.assertTrue(restarted.manual_pause)
        self.assertTrue(restarted.paused)
        restarted.halt_reason = "дневной лимит −$160"
        restarted.portfolio.day_key = "1999-01-01"
        restarted._refresh_halt()
        self.assertEqual(restarted.halt_reason, "")
        self.assertTrue(restarted.paused)
        self.assertTrue(restarted.manual_pause)


class _FakeResponse:
    def __init__(self, payload, status=200, headers=None):
        self.payload = payload
        self.status = status
        self.headers = headers or {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None

    async def json(self, content_type=None):
        return self.payload


class _FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def get(self, url, params=None):
        self.calls.append((url, dict(params or {})))
        return self.responses.pop(0)



class WalletApiTests(unittest.TestCase):
    def test_wallet_trade_pagination_does_not_stop_on_one_known_row(self) -> None:
        engine = TradingEngine(_cfg())
        known = _buy("0xknown", size="10", ts=1_000_100)
        fresh = _buy("0xfresh", size="11", ts=1_000_101)
        older = _buy("0xolder", size="12", ts=1_000_099)
        engine.copy._remember(event_key(known))
        engine.copy.seeded = True
        engine._session = _FakeSession([
            _FakeResponse({"data": [known, fresh], "pagination": {"has_more": True, "next_cursor": "next"}}),
            _FakeResponse({"data": [older], "pagination": {"has_more": False, "next_cursor": None}}),
        ])
        rows = asyncio.run(engine._fetch_wallet_trades(taker_only=False))
        self.assertEqual([row["transaction_hash"] for row in rows], ["0xfresh", "0xolder"])
        self.assertEqual(len(engine._session.calls), 2)

    def test_identical_rows_in_one_feed_page_keep_both_source_fills(self) -> None:
        engine = TradingEngine(_cfg())
        duplicate = _buy("0xidentical", size="10", price="0.40", ts=1_000_100)
        engine._session = _FakeSession([
            _FakeResponse({"data": [dict(duplicate), dict(duplicate)],
                           "pagination": {"has_more": False, "next_cursor": None}}),
        ])
        rows = asyncio.run(engine._fetch_wallet_trades(taker_only=False))
        self.assertEqual(len(rows), 2)
        self.assertNotEqual(event_key(rows[0]), event_key(rows[1]))
        first = engine.copy.observe(rows[0], now=1_000_110, cfg=engine.cfg)
        second = engine.copy.observe(rows[1], now=1_000_111, cfg=engine.cfg)
        self.assertIsNotNone(first)
        self.assertIsNotNone(second)
        self.assertEqual(len(engine.copy.jobs), 2)

    def test_order_book_http_failure_is_not_reported_as_empty_book(self) -> None:
        engine = TradingEngine(_cfg())
        engine._session = _FakeSession([
            _FakeResponse({}, status=503), _FakeResponse({}, status=503),
        ])
        with self.assertRaisesRegex(RuntimeError, "order book HTTP 503"):
            asyncio.run(engine._book("token-1"))

    def test_order_book_valid_empty_response_remains_distinct(self) -> None:
        engine = TradingEngine(_cfg())
        engine._session = _FakeSession([_FakeResponse({"bids": [], "asks": []})])
        self.assertEqual(asyncio.run(engine._book("token-1")), ([], []))

    def test_order_book_malformed_payload_is_not_treated_as_empty(self) -> None:
        engine = TradingEngine(_cfg())
        engine._session = _FakeSession([_FakeResponse({"data": []})])
        with self.assertRaisesRegex(ValueError, "invalid shape"):
            asyncio.run(engine._book("token-1"))

    def test_wallet_api_retries_transient_server_errors(self) -> None:
        from unittest.mock import AsyncMock, patch

        engine = TradingEngine(_cfg())
        engine._session = _FakeSession([
            _FakeResponse({}, status=500, headers={"Retry-After": "0"}),
            _FakeResponse({"data": [], "pagination": {"has_more": False}}),
        ])
        with patch("bot.engine.asyncio.sleep", new=AsyncMock()) as sleep:
            payload = asyncio.run(engine._wallet_api_page("https://example.test", {}, "test feed"))
        self.assertEqual(payload["data"], [])
        sleep.assert_awaited_once()


class TapeReplayTests(unittest.TestCase):
    @unittest.skipUnless(
        os.getenv("POLYBOT_RUN_NETWORK_TESTS") == "1",
        "live Data API replay is opt-in; default test suite must run offline",
    )
    def test_live_open_positions_snapshot_schema(self) -> None:
        url = (
            "https://data-api.polymarket.com/v2/positions"
            f"?user={DEFAULT_WALLET}&status=OPEN&filter_type=TOKENS"
            "&filter_amount=0.01&include_archived=true&limit=1000"
            f"&_={int(time.time()*1000)}"
        )
        request = urllib.request.Request(url, headers={"User-Agent": "PolyBot/2 read-only audit"})
        try:
            with urllib.request.urlopen(request, timeout=25) as response:
                payload = json.load(response)
        except Exception as exc:  # noqa: BLE001
            raise unittest.SkipTest(f"open positions API unavailable: {exc}") from exc
        self.assertIsInstance(payload, dict)
        rows = payload.get("data")
        pagination = payload.get("pagination")
        self.assertIsInstance(rows, list)
        self.assertIsInstance(pagination, dict)
        fallback_watermarks = 0
        for row in rows:
            self.assertEqual(str(row.get("proxy_wallet") or "").lower(), DEFAULT_WALLET)
            self.assertTrue(row.get("slug"))
            self.assertTrue(row.get("condition_id"))
            self.assertTrue(row.get("outcome"))
            self.assertGreater(float(row.get("current_size") or 0), 0)
            self.assertGreaterEqual(float(row.get("current_value") or 0), 0)
            if row.get("last_event_at") in (None, "", 0, "0"):
                fallback_watermarks += 1
        print(
            f"live opening snapshot: {len(rows)} rows, "
            f"{fallback_watermarks} snapshot-time watermark fallbacks, "
            f"has_more={pagination.get('has_more')}"
        )

    @unittest.skipUnless(
        os.getenv("POLYBOT_RUN_NETWORK_TESTS") == "1",
        "live Data API replay is opt-in; default test suite must run offline",
    )
    def test_last_six_hours_are_the_wallets_own_rows(self) -> None:
        """Tape-approximated: real trades, no historical book, so no fill prices."""
        now = time.time()
        since = now - 6 * 3600
        rows = _wallet_trades_since(since)
        if not rows:
            self.skipTest("wallet tape was empty")
        book = CopyBook()
        cfg = _cfg(copy_scale=Decimal("0.01"), copy_min_price=0, copy_max_price=1)
        accepted = []
        for row in rows:
            self.assertEqual(str(row.get("proxy_wallet") or "").lower(), DEFAULT_WALLET)
            job = book.observe(row, now=float(row.get("timestamp") or now), cfg=cfg)
            if job is not None:
                accepted.append(job)
        btc = [row for row in rows if str(row.get("slug") or "").startswith("btc-updown-5m-")]
        # The copier is no longer limited to BTC 5m: every market the wallet
        # touched is accepted.
        self.assertGreaterEqual(len(accepted), len(btc))
        shadow = ShadowBook()
        for job in accepted:
            if job.side == "BUY":
                shadow.buy(job.slug, job.outcome, job.wallet_size * Decimal("0.01"), job.wallet_price)
            else:
                shadow.sell(job.slug, job.outcome, job.wallet_size * Decimal("0.01"), job.wallet_price)
        print(
            f"tape-approximated replay: {len(rows)} wallet rows, "
            f"{len(accepted)} btc 5m copies, shadow pnl {shadow.cumulative()} (no book, no fees)"
        )


def _wallet_trades_since(since: float) -> list[dict]:
    cursor = None
    found: list[dict] = []
    for page in range(8):
        url = (
            "https://data-api.polymarket.com/v2/trades"
            f"?user={DEFAULT_WALLET}&limit=200&takerOnly=false&_={int(time.time()*1000)+page}"
        )
        if cursor:
            url += "&cursor=" + cursor
        request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        try:
            with urllib.request.urlopen(request, timeout=25) as response:
                payload = json.load(response)
        except Exception as exc:  # noqa: BLE001
            raise unittest.SkipTest(f"wallet tape unavailable: {exc}") from exc
        rows = payload.get("data") if isinstance(payload, dict) else payload
        if not rows:
            break
        for row in rows:
            if float(row.get("timestamp") or 0) >= since:
                found.append(row)
        oldest = min(float(row.get("timestamp") or 0) for row in rows)
        pagination = payload.get("pagination") if isinstance(payload, dict) else {}
        if oldest < since or not pagination or not pagination.get("has_more"):
            break
        cursor = pagination.get("next_cursor")
    return found


if __name__ == "__main__":
    unittest.main()


class SourceEventSizingIsolationTests(unittest.TestCase):
    def test_adaptive_carry_key_never_crosses_distinct_fills_in_one_transaction(self) -> None:
        engine = TradingEngine(_cfg(copy_size_mode="adaptive"))
        first = engine.copy.observe(_buy("0xsame-tx", size="5"), now=1_000_050, cfg=engine.cfg)
        second_row = _buy("0xsame-tx", size="5")
        second_row["price"] = "0.71"
        second_row["timestamp"] = 1_000_051
        second = engine.copy.observe(second_row, now=1_000_051, cfg=engine.cfg)
        self.assertIsNotNone(first)
        self.assertIsNotNone(second)
        self.assertEqual(first.tx, second.tx)
        self.assertNotEqual(first.event_id, second.event_id)
        scale = Decimal("0.1")
        first_key = engine._copy_size_key(first, scale)
        second_key = engine._copy_size_key(second, scale)
        self.assertNotEqual(first_key, second_key)

    def test_adaptive_sizing_does_not_transfer_subminimum_remainder_to_next_event(self) -> None:
        engine = TradingEngine(_cfg(copy_size_mode="adaptive"))
        first = engine.copy.observe(_buy("0xsame-tx", size="5"), now=1_000_050, cfg=engine.cfg)
        second_row = _buy("0xsame-tx", size="5")
        second_row["price"] = "0.71"
        second_row["timestamp"] = 1_000_051
        second = engine.copy.observe(second_row, now=1_000_051, cfg=engine.cfg)
        self.assertIsNotNone(first)
        self.assertIsNotNone(second)
        scale = Decimal("0.1")
        first_key = engine._copy_size_key(first, scale)
        second_key = engine._copy_size_key(second, scale)
        first_size, first_carry = engine._size_once(first, scale, first_key, Decimal("1"))
        second_size, second_carry = engine._size_once(second, scale, second_key, Decimal("1"))
        self.assertEqual(first_size, Decimal("0"))
        self.assertEqual(second_size, Decimal("0"))
        self.assertEqual(first_carry, Decimal("0.5"))
        self.assertEqual(second_carry, Decimal("0.5"))
        self.assertEqual(len(engine.copy.carry), 2)
