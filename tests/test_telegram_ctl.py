import asyncio
import tempfile
import unittest
from pathlib import Path

from bot.config import BotConfig
from bot.engine import TradingEngine
from bot.telegram_ctl import TelegramController


WALLET_A = "0x" + "1" * 40
WALLET_B = "0x" + "2" * 40


class TelegramWalletControlsTests(unittest.TestCase):
    def test_mode_buttons_and_add_wallet_flow(self):
        with tempfile.TemporaryDirectory() as tmp:
            engine = TradingEngine(BotConfig(
                db_path=str(Path(tmp) / "polybot.db"),
                copy_wallet=WALLET_A,
                copy_size_mode="adaptive",
                copy_import_positions=False,
                bankroll_usd=1500,
            ))
            telegram = TelegramController(engine)

            reply, keyboard = asyncio.run(telegram._handle("mode_exact"))
            self.assertIn("EXACT", reply)
            self.assertEqual(engine.cfg.copy_size_mode, "exact")
            self.assertTrue(keyboard.get("inline_keyboard"))

            reply, _ = asyncio.run(telegram._handle("mode_adaptive"))
            self.assertIn("ADAPTIVE", reply)
            self.assertEqual(engine.cfg.copy_size_mode, "adaptive")

            reply, _ = asyncio.run(telegram._handle("wallet_add"))
            self.assertIn("публичный адрес", reply.lower())
            self.assertTrue(telegram._awaiting_wallet)

            reply, _ = asyncio.run(telegram._handle(WALLET_B))
            self.assertIn(WALLET_B, reply)
            self.assertEqual(engine.cfg.copy_wallet, WALLET_B)
            self.assertFalse(telegram._awaiting_wallet)

            reply, keyboard = asyncio.run(telegram._handle("wallets"))
            self.assertIn(WALLET_A, reply)
            self.assertIn(WALLET_B, reply)
            self.assertTrue(any(
                row and row[0].get("callback_data", "").startswith("wallet:")
                for row in keyboard["inline_keyboard"]
            ))
            asyncio.run(engine.stop())


if __name__ == "__main__":
    unittest.main()
