"""Second PAPER account (maker strategy) runs beside the copier without sharing state."""

from __future__ import annotations

import asyncio
import os
from decimal import Decimal

from bot.config import BotConfig
from bot.engine import TradingEngine
from bot.telegram_ctl import TelegramController
from bot.wallet_profiles import WalletProfileStore


def test_maker_account_has_its_own_database_and_leaves_the_registry_alone(tmp_path):
    cfg = BotConfig(db_path=str(tmp_path / "polybot.db"), bankroll_usd=2500, copy_import_positions=False)
    copy = TradingEngine(cfg)
    maker_cfg = cfg.maker_config()
    assert maker_cfg.strategy == "maker_ladder"
    assert maker_cfg.db_path == os.path.join(str(tmp_path), "polybot-maker.db")
    assert maker_cfg.telegram_bot_token == "" and maker_cfg.paper_reset_id == ""
    maker = TradingEngine(maker_cfg)
    try:
        assert maker.cfg.db_path.endswith("polybot-maker.db"), "registry must not redirect the maker DB"
        assert maker.mode == "paper"
        assert maker.portfolio.initial_cash == Decimal("2500")
        registry = WalletProfileStore(cfg.db_path, cfg.copy_wallet, "adaptive", 2500)
        assert all(p["db_path"].endswith("polybot.db") for p in registry.list_profiles())
        registry.close()
        # Money in one account never appears in the other.
        maker.portfolio.adjust_capital(Decimal("100"))
        assert copy.portfolio.initial_cash == Decimal("2500")
    finally:
        copy.ledger.close()
        maker.ledger.close()


def test_maker_bankroll_override(tmp_path):
    cfg = BotConfig(db_path=str(tmp_path / "p.db"), bankroll_usd=2500, maker_bankroll_usd=1000)
    assert cfg.maker_config().bankroll_usd == 1000


def test_compare_screen_and_maker_toggle(tmp_path):
    cfg = BotConfig(db_path=str(tmp_path / "polybot.db"), bankroll_usd=2500, copy_import_positions=False)
    copy, maker = TradingEngine(cfg), TradingEngine(cfg.maker_config())
    tg = TelegramController(copy, maker=maker)
    try:
        text, keyboard = asyncio.run(tg.handle("cmp", callback=True))
        assert "Сравнение стратегий" in text and "Мейкер-стратегия" in text
        maker.paused = True
        text, keyboard = asyncio.run(tg.handle("mk:resume", callback=True))
        assert not maker.paused
        asyncio.run(tg.handle("mk:pause", callback=True))
        assert maker.paused and maker.manual_pause
        assert not copy.manual_pause, "the copy account is untouched"
    finally:
        copy.ledger.close()
        maker.ledger.close()
