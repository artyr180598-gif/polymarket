"""Live-safety guard (owner's decision 02.12: real mode exists, OFF by default).

* The exchange SDK is imported only inside ``live_broker.create_owner_client``
  (lazily), never at module level, so the paper bot cannot load a signer.
* Real trading needs LIVE_ENABLED **and** the Deposit Wallet **and** its owner
  key **and** the Relayer key + address; anything less runs PAPER.
* A real account always starts stopped; nothing resumes it automatically.
* The owner key and the Relayer key never appear in reprs, logs, exports or the API.
"""

from __future__ import annotations

import ast
import asyncio
import os
import re
from pathlib import Path

from bot.config import BotConfig
from bot.engine import TradingEngine

ROOT = Path(__file__).resolve().parents[1]
SOURCES = sorted((ROOT / "bot").glob("*.py")) + [ROOT / "main.py"]
SIGNING = {"polymarket", "py_clob_client", "eth_account", "web3", "eth_keys"}
SECRET = "0x" + "ab" * 32


def _module_level_imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in tree.body:  # top level only: function-local imports are lazy
        if isinstance(node, ast.Import):
            names.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            names.add(node.module.split(".")[0])
    return names


def test_signing_sdk_is_never_imported_at_module_level():
    for path in SOURCES:
        assert not (_module_level_imports(path) & SIGNING), f"{path.name} imports a signer at load time"


def test_only_the_live_broker_mentions_the_sdk():
    for path in SOURCES:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module and node.module.split(".")[0] in SIGNING:
                assert path.name == "live_broker.py", path.name


def test_no_private_key_is_committed():
    pattern = re.compile(r"0x[0-9a-fA-F]{64}\b")
    for path in list((ROOT / "bot").glob("*.py")) + [ROOT / "main.py", ROOT / ".env.example"] + list((ROOT / "docs").glob("*.md")):
        assert not pattern.search(path.read_text(encoding="utf-8")), path.name


def test_live_needs_switch_wallet_and_every_credential(tmp_path, monkeypatch):
    for key in ("LIVE_ENABLED", "POLYMARKET_DEPOSIT_WALLET", "POLYMARKET_PRIVATE_KEY",
                "POLYMARKET_RELAYER_API_KEY", "POLYMARKET_RELAYER_API_KEY_ADDRESS"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("TRADING_MODE", "live")
    monkeypatch.setenv("STRATEGY", "maker_ladder")
    monkeypatch.setenv("DB_PATH", str(tmp_path / "p.db"))
    monkeypatch.chdir(tmp_path)
    cfg = BotConfig.from_env(env_file=os.devnull)
    assert cfg.trading_mode == "paper" and not cfg.live_ready
    for kwargs in ({}, {"live_enabled": True}, {"live_enabled": True, "polymarket_deposit_wallet": "0xW"},
                   {"live_enabled": True, "polymarket_deposit_wallet": "0xW", "polymarket_private_key": SECRET},
                   {"polymarket_deposit_wallet": "0xW", "polymarket_private_key": SECRET,
                    "polymarket_relayer_api_key": "rk", "polymarket_relayer_address": "0xR"}):
        config = BotConfig(db_path=str(tmp_path / "x.db"), strategy="maker_ladder", **kwargs).live_config()
        engine = TradingEngine(config)
        try:
            assert engine.mode == "paper", kwargs
        finally:
            engine.ledger.close()


def _live_cfg(tmp_path) -> BotConfig:
    return BotConfig(db_path=str(tmp_path / "main.db"), strategy="maker_ladder", live_enabled=True,
                     polymarket_deposit_wallet="0xW", polymarket_private_key=SECRET,
                     polymarket_relayer_api_key="relayer-secret", polymarket_relayer_address="0xR").live_config()


def test_real_account_always_starts_stopped(tmp_path):
    engine = TradingEngine(_live_cfg(tmp_path))
    try:
        assert engine.mode == "live" and engine.paused
        engine.resume()  # no exchange connection yet: refused
        assert engine.paused
    finally:
        engine.ledger.close()


def test_main_never_resumes_the_real_account():
    text = (ROOT / "main.py").read_text(encoding="utf-8")
    assert "live.resume(" not in text


def test_credentials_never_leak(tmp_path):
    cfg = _live_cfg(tmp_path)
    assert SECRET not in repr(cfg) and "relayer-secret" not in repr(cfg)
    engine = TradingEngine(cfg)
    try:
        blobs = [repr(engine.cfg), str(engine.snapshot()), str(engine.health()), str(engine.live_view()),
                 str(engine.settings())]
        assert not any(SECRET in blob or "relayer-secret" in blob for blob in blobs)
    finally:
        engine.ledger.close()


def test_paper_bot_never_creates_an_exchange_client(tmp_path):
    engine = TradingEngine(BotConfig(db_path=str(tmp_path / "p.db"), strategy="maker_ladder"))
    called = []

    async def factory(**kwargs):
        called.append(kwargs)

    engine._live_client_factory = factory
    try:
        assert engine.mode == "paper"
        asyncio.run(engine._live_start()) if engine.mode == "live" else None
        assert called == []
    finally:
        engine.ledger.close()
