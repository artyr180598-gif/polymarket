"""Telegram UI: every button routes to a real screen; nothing changes without confirmation."""

from __future__ import annotations

import asyncio
import re
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from bot.config import BotConfig
from bot.engine import TradingEngine
from bot.telegram_ctl import LEGACY, TelegramController

WALLET_A = "0x" + "1" * 40
WALLET_B = "0x" + "2" * 40


def _run(coro):
    return asyncio.run(coro)


def _callbacks(keyboard: dict) -> list[str]:
    return [b["callback_data"] for row in keyboard.get("inline_keyboard", []) for b in row]


def _ok_token(keyboard: dict) -> str:
    return next(c for c in _callbacks(keyboard) if c.startswith("ok:"))


class TelegramTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.engine = TradingEngine(BotConfig(
            db_path=str(Path(self.tmp.name) / "polybot.db"), copy_wallet=WALLET_A,
            copy_size_mode="adaptive", copy_import_positions=False, bankroll_usd=4500,
        ))
        self.tg = TelegramController(self.engine)

    def tearDown(self) -> None:
        _run(self.engine.stop())
        self.tmp.cleanup()

    def press(self, data: str):
        return _run(self.tg.handle(data, callback=True))

    def type(self, text: str):
        return _run(self.tg.handle(text))

    def test_every_reachable_button_has_a_working_handler(self) -> None:
        seen: set[str] = set()
        queue = ["m"]
        # Buttons with side effects are exercised by dedicated tests.
        skip_prefixes = ("ok:", "wsw:", "smy:", "tg:", "sat:", "pause", "resume")
        while queue:
            data = queue.pop()
            if data in seen:
                continue
            seen.add(data)
            text, keyboard = self.press(data)
            self.assertTrue(text, data)
            self.assertNotIn("Не удалось выполнить", text, data)
            self.assertLessEqual(len(text), 4000, data)
            for callback in _callbacks(keyboard):
                self.assertLessEqual(len(callback.encode()), 64)
                if not callback.startswith(skip_prefixes):
                    queue.append(callback)
        for required in ("pf", "bot", "pos:0", "h:all:d:0", "st", "w", "set", "hl", "help",
                         "sm", "sa", "wadd", "wchk", "hp:terms", "hp:pnl", "hp:skips"):
            self.assertIn(required, seen)

    def test_status_labels_and_main_menu(self) -> None:
        text, keyboard = self.press("m")
        self.assertRegex(text, "(🟢|🟡|🟠|🔴|⏸)")
        self.assertIn("PAPER", text)
        self.assertEqual(len(_callbacks(keyboard)), 10)

    def test_pasted_address_never_switches_without_confirmation(self) -> None:
        text, keyboard = self.type(WALLET_B)
        self.assertEqual(self.engine.cfg.copy_wallet, WALLET_A)
        self.assertIn("Переключить", text)
        self.assertIn(f"wsw:{WALLET_B}", _callbacks(keyboard))
        self.press("wadd")
        self.type(WALLET_B)
        self.assertEqual(self.engine.cfg.copy_wallet, WALLET_A)
        text, _ = self.press(f"wsw:{WALLET_B}")
        self.assertEqual(self.engine.cfg.copy_wallet, WALLET_B)
        self.assertIn(WALLET_B, text)
        text, keyboard = self.press("w")
        self.assertIn(WALLET_B, text)

    def test_check_address_only_validates(self) -> None:
        self.press("wchk")
        text, keyboard = self.type("0x1234")
        self.assertIn("не подходит", text)
        self.press("wchk")
        text, keyboard = self.type(WALLET_B)
        self.assertEqual(self.engine.cfg.copy_wallet, WALLET_A)
        self.assertFalse(any(c.startswith("wsw:") for c in _callbacks(keyboard)))

    def test_private_key_like_input_is_rejected(self) -> None:
        self.press("wadd")
        text, _ = self.type("0x" + "a" * 64)
        self.assertIn("не подходит", text)
        self.assertEqual(self.engine.cfg.copy_wallet, WALLET_A)

    def test_size_mode_requires_confirmation(self) -> None:
        text, keyboard = self.press("smy:exact")
        self.assertEqual(self.engine.cfg.copy_size_mode, "adaptive")
        text, _ = self.press(_ok_token(keyboard))
        self.assertEqual(self.engine.cfg.copy_size_mode, "exact")
        # Legacy buttons from old messages still route to the confirm step.
        text, keyboard = self.press("mode_adaptive")
        self.assertEqual(self.engine.cfg.copy_size_mode, "exact")
        self.press(_ok_token(keyboard))
        self.assertEqual(self.engine.cfg.copy_size_mode, "adaptive")

    def test_numeric_setting_validates_confirms_and_persists(self) -> None:
        self.press("si:copy_max_trade_pct")
        text, _ = self.type("250")
        self.assertIn("❌", text)
        text, keyboard = self.type("2,5")
        self.assertIn("2.5%", text)
        self.assertEqual(self.engine.cfg.copy_max_trade_pct, 5.0)
        self.press(_ok_token(keyboard))
        self.assertEqual(self.engine.cfg.copy_max_trade_pct, 2.5)
        self.assertEqual(self.engine.ledger.load_settings()["copy_max_trade_pct"], 2.5)

    def test_reserve_maps_to_utilization(self) -> None:
        self.press("si:reserve_pct")
        _, keyboard = self.type("40")
        self.press(_ok_token(keyboard))
        self.assertAlmostEqual(self.engine.cfg.copy_adaptive_utilization, 0.60)

    def test_capital_adjustment_requires_confirmation(self) -> None:
        self.press("si:capital")
        _, keyboard = self.type("+500")
        self.assertEqual(self.engine.portfolio.initial_cash, Decimal("4500"))
        text, _ = self.press(_ok_token(keyboard))
        self.assertEqual(self.engine.portfolio.initial_cash, Decimal("5000"))
        self.assertIn("Учебные деньги: +$500.00", text)
        self.assertTrue(self.engine.verify_accounting(full=True)["ok"])

    def test_balance_advice_adapts_to_the_balance(self) -> None:
        self.engine._copy_wallet_value = Decimal("27000")
        text, keyboard = self.press("adv")
        self.assertIn("Рекомендации", text)
        self.assertIn("11.7%", text)  # 4500 × 0.7 / 27000
        self.assertIn("si:capital", _callbacks(keyboard))
        self.engine.adjust_capital("-4100")  # $400 balance
        text, _ = self.press("adv")
        self.assertIn("меньше $500", text)

    def test_expired_or_unknown_confirmation_does_nothing(self) -> None:
        text, _ = self.press("ok:deadbeef")
        self.assertIn("устарело", text)

    def test_asset_toggle_keeps_at_least_one(self) -> None:
        self.assertEqual(self.engine.cfg.enabled_assets, ["BTC"])
        text, _ = self.press("sat:BTC")
        self.assertIn("хотя бы один", text)
        self.assertEqual(self.engine.cfg.enabled_assets, ["BTC"])
        self.press("sat:ETH")
        self.assertEqual(self.engine.cfg.enabled_assets, ["BTC", "ETH"])

    def test_toggles_flip_and_persist(self) -> None:
        self.press("tg:notify_fills")
        self.assertFalse(self.engine.cfg.notify_fills)
        self.press("tg:copy_aggregate")
        self.assertFalse(self.engine.cfg.copy_aggregate)

    def test_pause_and_resume(self) -> None:
        self.engine.paused = False
        text, keyboard = self.press("pause")
        self.assertTrue(self.engine.paused)
        self.assertIn("⏸", text)
        self.assertIn("resume", _callbacks(keyboard))
        self.press("resume")
        self.assertFalse(self.engine.paused)

    def test_legacy_callbacks_all_route(self) -> None:
        for old in LEGACY:
            text, _ = self.press(old)
            self.assertTrue(text)
            self.assertNotIn("Не удалось выполнить", text)

    def test_slash_commands(self) -> None:
        for command in ("/start", "/status", "/pnl", "/positions", "/history", "/stats",
                        "/wallet", "/settings", "/health", "/help", "/unknown"):
            text, _ = self.type(command)
            self.assertTrue(text)

    def test_html_in_dynamic_text_is_escaped(self) -> None:
        from bot import tg_views as v

        self.assertEqual(v.reason_ru("order book HTTP 404: <html>"), "у рынка больше нет стакана")
        self.assertNotIn("<html>", v.reason_ru("weird <b>reason"))

    def test_every_stored_reason_code_has_a_translation(self) -> None:
        from bot import tg_views as v

        source = Path("bot/engine.py").read_text(encoding="utf-8")
        codes = set(re.findall(r'reason="([a-z][a-z ]+)"', source))
        codes |= set(re.findall(r'_skip_copy\(job, "([a-z][a-z ]+)"', source))
        for code in codes:
            self.assertNotEqual(v.reason_ru(code), code, f"untranslated reason {code!r}")


if __name__ == "__main__":
    unittest.main()
