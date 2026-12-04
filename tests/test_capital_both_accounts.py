"""Paper money is added to both paper accounts; a one-time catch-up for the twin."""

from __future__ import annotations

import asyncio
import re
from decimal import Decimal as D

from bot.engine import TradingEngine
from bot.telegram_ctl import TelegramController
from tests.test_cautious_twin import _cfg


def _pair(tmp_path, bank=150):
    cfg = _cfg(tmp_path)
    cfg.bankroll_usd = bank
    return TradingEngine(cfg), TradingEngine(cfg.cautious_config())


def _confirm(ctl, amount: str) -> str:
    asyncio.run(ctl.handle("si:capital", callback=True))
    text, kb = asyncio.run(ctl.handle(amount))
    assert "оба учебных счёта" in text
    token = re.search(r"ok:[^'\"]+", str(kb)).group(0)
    done, _ = asyncio.run(ctl.handle(token, callback=True))
    return done


def test_the_button_adds_to_both_accounts_and_limits_follow(tmp_path):
    main, twin = _pair(tmp_path)
    try:
        main._live_resize(); twin._live_resize()
        ctl = TelegramController(main, maker=twin)
        done = _confirm(ctl, "300")
        assert "на обоих счетах" in done
        assert main.portfolio.initial_cash == D("450") and twin.portfolio.initial_cash == D("450")
        assert main.cfg.max_window_risk_usd == twin.cfg.max_window_risk_usd == 14.4   # 3.2 % of 450
        done = _confirm(ctl, "-100")
        assert main.portfolio.initial_cash == D("350") and twin.portfolio.initial_cash == D("350")
        assert main.verify_accounting(full=True)["ok"] and twin.verify_accounting(full=True)["ok"]
    finally:
        main.ledger.close(); twin.ledger.close()


def test_withdrawal_needs_free_money_on_both(tmp_path):
    main, twin = _pair(tmp_path)
    try:
        main.adjust_capital("500")
        ctl = TelegramController(main, maker=twin)
        asyncio.run(ctl.handle("si:capital", callback=True))
        text, _ = asyncio.run(ctl.handle("-300"))
        assert "оба учебных счёта" not in text and twin.portfolio.initial_cash == D("150")
    finally:
        main.ledger.close(); twin.ledger.close()


def test_one_time_catch_up_gives_the_twin_the_missing_money(tmp_path):
    main, twin = _pair(tmp_path)
    try:
        main.adjust_capital("300")
        assert main.align_twin_capital(twin) == D("300")
        assert twin.portfolio.initial_cash == D("450")
        assert twin.cfg.max_window_risk_usd == 14.4
        main.adjust_capital("50")                   # a later restart never repeats it
        assert main.align_twin_capital(twin) == 0 and twin.portfolio.initial_cash == D("450")
        assert twin.verify_accounting(full=True)["ok"]
    finally:
        main.ledger.close(); twin.ledger.close()


def test_catch_up_persists_across_restart(tmp_path):
    main, twin = _pair(tmp_path)
    main.adjust_capital("300")
    main.align_twin_capital(twin)
    main.ledger.close(); twin.ledger.close()
    main, twin = _pair(tmp_path)
    try:
        assert twin.portfolio.initial_cash == D("450")
        assert main.align_twin_capital(twin) == 0 and twin.portfolio.initial_cash == D("450")
    finally:
        main.ledger.close(); twin.ledger.close()
