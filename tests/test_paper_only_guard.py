"""Architecture guard: the codebase must not be able to place real orders."""

from __future__ import annotations

import ast
import os
import re
from pathlib import Path

from bot.config import BotConfig
from bot.engine import TradingEngine

ROOT = Path(__file__).resolve().parents[1]
SOURCES = sorted((ROOT / "bot").glob("*.py")) + [ROOT / "main.py"]


def _imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            names.add(node.module.split(".")[0])
    return names


def test_no_exchange_sdk_or_signing_library_is_imported():
    forbidden = {"polymarket", "py_clob_client", "eth_account", "web3", "eth_keys"}
    for path in SOURCES:
        assert not (_imports(path) & forbidden), f"{path.name} imports a signing/exchange SDK"


def test_requirements_do_not_ship_an_order_client():
    text = (ROOT / "requirements.txt").read_text(encoding="utf-8").lower()
    for name in ("polymarket-client", "py-clob-client", "web3", "eth-account"):
        assert name not in text


def test_no_live_broker_or_private_key_setting_exists():
    import bot.execution as execution

    assert not hasattr(execution, "LiveBroker")
    for field in ("private_key", "wallet_address", "relayer_api_key", "builder_secret"):
        assert field not in BotConfig.__dataclass_fields__


def test_no_order_submission_endpoint_in_sources():
    # Public read-only endpoints only. POST /order, /orders or /auth are the
    # CLOB write API and must never appear in this codebase.
    pattern = re.compile(r"clob\.polymarket\.com/(order|orders|auth)\b")
    for path in SOURCES:
        assert not pattern.search(path.read_text(encoding="utf-8")), path.name


def test_live_mode_request_still_runs_paper(tmp_path, monkeypatch):
    monkeypatch.setenv("TRADING_MODE", "live")
    monkeypatch.setenv("DB_PATH", str(tmp_path / "p.db"))
    monkeypatch.chdir(tmp_path)
    cfg = BotConfig.from_env(env_file=os.devnull)
    assert cfg.trading_mode == "paper"
    engine = TradingEngine(BotConfig(db_path=str(tmp_path / "q.db"), trading_mode="live"))
    try:
        assert engine.mode == "paper"
        assert not hasattr(engine, "live")
    finally:
        engine.ledger.close()
