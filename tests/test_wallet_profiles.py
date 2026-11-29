import asyncio
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from bot.wallet_profiles import WalletProfileStore
from bot.config import BotConfig
from bot.engine import TradingEngine


WALLET_A = "0x" + "1" * 40
WALLET_B = "0x" + "2" * 40


class WalletProfileStoreTests(unittest.TestCase):
    def test_wallets_have_isolated_persistent_ledgers(self):
        with tempfile.TemporaryDirectory() as tmp:
            default_db = str(Path(tmp) / "polybot.db")
            store = WalletProfileStore(default_db, WALLET_A, "adaptive", 1500)
            first = store.active()
            self.assertEqual(first["address"], WALLET_A)
            self.assertEqual(first["db_path"], default_db)

            second = store.ensure(WALLET_B, "adaptive", 1500)
            self.assertNotEqual(first["db_path"], second["db_path"])
            self.assertTrue(second["db_path"].endswith(WALLET_B[2:] + ".sqlite3"))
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
            conn.execute("CREATE TABLE copies (mode TEXT, status TEXT)")
            conn.execute(
                "INSERT INTO kv(k,v) VALUES(?,?)",
                ("portfolio:paper", json.dumps({
                    "portfolio": {
                        "initial_cash": "1500",
                        "cash": "1400",
                        "realized": "12.34",
                        "markets": {"m": {"outcomes": {"Up": {"shares": "3"}}}},
                    }
                })),
            )
            conn.execute("INSERT INTO copies(mode,status) VALUES('paper','FILLED')")
            conn.commit()
            conn.close()
            by_address = {row["address"]: row for row in store.list_profiles()}
            history = by_address[WALLET_B]["history"]
            self.assertEqual(history["realized"], 12.34)
            self.assertEqual(history["fills"], 1)
            self.assertEqual(history["open_positions"], 1)
            store.close()

    def test_engine_switches_to_separate_wallet_ledger(self):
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
            self.assertNotEqual(engine.cfg.db_path, original_path)
            self.assertEqual(len(engine.list_copy_wallets()), 2)
            asyncio.run(engine.stop())

    def test_invalid_wallet_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = WalletProfileStore(str(Path(tmp) / "polybot.db"), WALLET_A)
            with self.assertRaises(ValueError):
                store.ensure("not-a-wallet")
            store.close()


if __name__ == "__main__":
    unittest.main()
