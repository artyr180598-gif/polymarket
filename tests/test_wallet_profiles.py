import asyncio
import json
import sqlite3
import tempfile
import unittest
import time
from pathlib import Path
from decimal import Decimal

from bot.wallet_profiles import WalletProfileStore
from bot.config import BotConfig
from bot.engine import TradingEngine
from bot.ledger import Ledger


WALLET_A = "0x" + "1" * 40
WALLET_B = "0x" + "2" * 40


class WalletProfileStoreTests(unittest.TestCase):
    def test_wallets_share_one_persistent_account_and_keep_individual_modes(self):
        with tempfile.TemporaryDirectory() as tmp:
            default_db = str(Path(tmp) / "polybot.db")
            store = WalletProfileStore(default_db, WALLET_A, "adaptive", 1500)
            first = store.active()
            self.assertEqual(first["address"], WALLET_A)
            self.assertEqual(first["db_path"], default_db)

            second = store.ensure(WALLET_B, "adaptive", 1500)
            self.assertEqual(first["db_path"], second["db_path"])
            self.assertEqual(second["bankroll_usd"], 1500.0)
            store.set_mode(WALLET_B, "exact")
            store.set_active(WALLET_B)
            store.close()

            reopened = WalletProfileStore(default_db, WALLET_A, "adaptive", 1500)
            active = reopened.active()
            self.assertEqual(active["address"], WALLET_B)
            self.assertEqual(active["size_mode"], "exact")
            self.assertEqual(len(reopened.list_profiles()), 2)
            reopened.close()

    def test_wallet_list_reports_that_wallets_own_realized_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = WalletProfileStore(str(Path(tmp) / "polybot.db"), WALLET_A)
            profile = store.ensure(WALLET_B, "adaptive", 1500)
            conn = sqlite3.connect(profile["db_path"])
            conn.execute("CREATE TABLE kv (k TEXT PRIMARY KEY, v TEXT NOT NULL)")
            conn.execute("CREATE TABLE copies (mode TEXT, status TEXT, wallet TEXT)")
            conn.execute(
                "INSERT INTO kv(k,v) VALUES(?,?)",
                ("portfolio:paper", json.dumps({
                    "portfolio": {
                        "initial_cash": "1500",
                        "cash": "1400",
                        "reserved": "0",
                        "realized": "12.34",
                        "markets": {"m": {"closed": False, "outcomes": {"Up": {"shares": "3", "cost": "1.5"}}}},
                    },
                    "marks": [{"slug": "m", "outcome": "Up", "best_bid": "0.60", "updated_at": time.time()}],
                })),
            )
            conn.execute("INSERT INTO copies(mode,status,wallet) VALUES('paper','FILLED',?)", (WALLET_B,))
            conn.commit()
            conn.close()
            by_address = {row["address"]: row for row in store.list_profiles()}
            history = by_address[WALLET_B]["history"]
            self.assertEqual(history["realized"], 12.34)
            self.assertEqual(history["fills"], 1)
            self.assertEqual(history["open_positions"], 1)
            self.assertAlmostEqual(history["unrealized"], -110.54, places=2)
            self.assertAlmostEqual(history["total_pnl"], -98.20, places=2)
            self.assertAlmostEqual(history["equity"], 1401.80, places=2)
            store.close()

    def test_engine_switches_wallet_without_switching_shared_account(self):
        with tempfile.TemporaryDirectory() as tmp:
            default_db = str(Path(tmp) / "polybot.db")
            cfg = BotConfig(
                db_path=default_db,
                copy_wallet=WALLET_A,
                copy_size_mode="adaptive",
                copy_import_positions=False,
                bankroll_usd=1500,
            )
            engine = TradingEngine(cfg)
            original_path = engine.cfg.db_path
            result = asyncio.run(engine.switch_copy_wallet(WALLET_B))
            self.assertTrue(result["changed"])
            self.assertEqual(engine.cfg.copy_wallet, WALLET_B)
            self.assertEqual(engine.cfg.db_path, original_path)
            self.assertEqual(engine.portfolio.cash, Decimal("1500"))
            self.assertEqual(len(engine.list_copy_wallets()), 2)
            asyncio.run(engine.stop())

    def test_switching_wallets_preserves_one_shared_portfolio(self):
        with tempfile.TemporaryDirectory() as tmp:
            default_db = str(Path(tmp) / "polybot.db")
            cfg = BotConfig(
                db_path=default_db,
                copy_wallet=WALLET_A,
                copy_size_mode="adaptive",
                copy_import_positions=False,
                bankroll_usd=1500,
            )
            engine = TradingEngine(cfg)
            engine.portfolio.buy_fill(
                slug="btc-updown-5m-1000000", condition_id="condition-a",
                asset="BTC", timeframe="5m", outcome="Up",
                shares=Decimal("10"), price=Decimal("0.50"), fee=Decimal("0"),
            )
            engine._persist()

            asyncio.run(engine.switch_copy_wallet(WALLET_B))
            self.assertEqual(engine.cfg.copy_wallet, WALLET_B)
            self.assertEqual(engine.portfolio.cash, Decimal("1495.00"))
            self.assertIn("btc-updown-5m-1000000", engine.portfolio.markets)

            engine.portfolio.buy_fill(
                slug="eth-updown-5m-1000000", condition_id="condition-b",
                asset="ETH", timeframe="5m", outcome="Down",
                shares=Decimal("4"), price=Decimal("0.25"), fee=Decimal("0"),
            )
            engine._persist()

            asyncio.run(engine.switch_copy_wallet(WALLET_A))
            self.assertEqual(engine.cfg.copy_wallet, WALLET_A)
            self.assertEqual(
                engine.portfolio.markets["btc-updown-5m-1000000"].lot("Up").shares,
                Decimal("10"),
            )
            self.assertEqual(
                engine.portfolio.markets["eth-updown-5m-1000000"].lot("Down").shares,
                Decimal("4"),
            )

            asyncio.run(engine.switch_copy_wallet(WALLET_B))
            self.assertEqual(
                engine.portfolio.markets["eth-updown-5m-1000000"].lot("Down").shares,
                Decimal("4"),
            )
            self.assertIn("btc-updown-5m-1000000", engine.portfolio.markets)
            self.assertEqual(engine.portfolio.cash, Decimal("1494.00"))
            asyncio.run(engine.stop())

    def test_copy_state_and_event_history_are_scoped_inside_shared_ledger(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = str(Path(tmp) / "shared.db")
            a = Ledger(db, scope_wallet=WALLET_A)
            b = Ledger(db, scope_wallet=WALLET_B)
            a.save_copy_checkpoint("paper", {"portfolio": {"cash": "4500"}}, {"source": "a"}, [])
            b.save_copy_checkpoint("paper", {"portfolio": {"cash": "4499"}}, {"source": "b"}, [])
            self.assertEqual(a.load_copy("paper"), {"source": "a"})
            self.assertEqual(b.load_copy("paper"), {"source": "b"})
            self.assertEqual(a.load_portfolio("paper"), {"portfolio": {"cash": "4499"}})
            a.record_copy(mode="paper", slug="market-a", tx="tx-a", event_id="event-a", status="FILLED")
            b.record_copy(mode="paper", slug="market-b", tx="tx-b", event_id="event-b", status="FILLED")
            self.assertEqual(a.applied_events("paper"), ["event-a"])
            self.assertEqual(b.applied_events("paper"), ["event-b"])
            self.assertEqual([row["slug"] for row in a.copies("paper")], ["market-a"])
            self.assertEqual([row["slug"] for row in b.copies("paper")], ["market-b"])
            a.close()
            b.close()
    def test_invalid_wallet_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = WalletProfileStore(str(Path(tmp) / "polybot.db"), WALLET_A)
            with self.assertRaises(ValueError):
                store.ensure("not-a-wallet")
            store.close()


if __name__ == "__main__":
    unittest.main()
