"""Persistent per-wallet PAPER profiles.

Each target wallet owns a separate SQLite ledger file. The registry stores
only public wallet addresses and non-secret settings; no private keys or API
credentials are stored here.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import time
from pathlib import Path
from typing import Any

_ADDRESS = re.compile(r"^0x[0-9a-fA-F]{40}$")
_MODES = {"adaptive", "exact", "scale", "fixed"}


def valid_address(value: str) -> bool:
    return bool(_ADDRESS.fullmatch(str(value or "").strip()))


class WalletProfileStore:
    def __init__(self, current_db_path: str, default_wallet: str,
                 default_mode: str = "adaptive", bankroll_usd: float = 1500.0) -> None:
        current = Path(current_db_path).expanduser().resolve()
        self.registry_path = str(current.parent / "polybot-profiles.sqlite3")
        os.makedirs(str(current.parent), exist_ok=True)
        self.conn = sqlite3.connect(self.registry_path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS wallet_profiles (
                address TEXT PRIMARY KEY,
                db_path TEXT NOT NULL UNIQUE,
                size_mode TEXT NOT NULL DEFAULT 'adaptive',
                bankroll_usd REAL NOT NULL DEFAULT 1500,
                created_at REAL NOT NULL,
                last_used_at REAL NOT NULL
            )
        """)
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS profile_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
        """)
        self.conn.commit()
        row = self.conn.execute(
            "SELECT value FROM profile_meta WHERE key='default_db_path'"
        ).fetchone()
        if row:
            self.default_db_path = str(row["value"])
        else:
            self.default_db_path = str(current)
            self.conn.execute(
                "INSERT OR REPLACE INTO profile_meta(key,value) VALUES('default_db_path',?)",
                (self.default_db_path,),
            )
            self.conn.commit()
        # Rebuild the registry without UNIQUE(db_path): all target wallets now
        # point to the same PAPER account database.
        unique_path = False
        for idx in self.conn.execute("PRAGMA index_list(wallet_profiles)").fetchall():
            if not idx["unique"]:
                continue
            cols = self.conn.execute("PRAGMA index_info(" + idx["name"] + ")").fetchall()
            if [col["name"] for col in cols] == ["db_path"]:
                unique_path = True
                break
        if unique_path:
            self.conn.execute("ALTER TABLE wallet_profiles RENAME TO wallet_profiles_old")
            self.conn.execute("""CREATE TABLE wallet_profiles (
                address TEXT PRIMARY KEY, db_path TEXT NOT NULL,
                size_mode TEXT NOT NULL DEFAULT "adaptive",
                bankroll_usd REAL NOT NULL DEFAULT 4500,
                created_at REAL NOT NULL, last_used_at REAL NOT NULL)""")
            self.conn.execute("""INSERT INTO wallet_profiles
                (address,db_path,size_mode,bankroll_usd,created_at,last_used_at)
                SELECT address, ?, size_mode, ?, created_at, last_used_at
                FROM wallet_profiles_old""", (self.default_db_path, float(bankroll_usd)))
            self.conn.execute("DROP TABLE wallet_profiles_old")
        else:
            self.conn.execute("UPDATE wallet_profiles SET db_path=?, bankroll_usd=?",
                              (self.default_db_path, float(bankroll_usd)))
        self.conn.commit()
        if valid_address(default_wallet):
            self.ensure(default_wallet, default_mode, bankroll_usd, prefer_default=True)
        if not self.active() and valid_address(default_wallet):
            self.set_active(default_wallet)

    def close(self) -> None:
        self.conn.close()

    def _db_path_for(self, address: str, prefer_default: bool = False) -> str:
        if prefer_default:
            return self.default_db_path
        parent = Path(self.default_db_path).parent
        return self.default_db_path

    def ensure(self, address: str, size_mode: str = "adaptive",
               bankroll_usd: float = 4500.0, *, prefer_default: bool = False) -> dict[str, Any]:
        address = str(address or "").strip().lower()
        if not valid_address(address):
            raise ValueError("Неверный адрес кошелька: нужен адрес 0x и 40 hex-символов.")
        mode = size_mode if size_mode in _MODES else "adaptive"
        row = self.conn.execute(
            "SELECT * FROM wallet_profiles WHERE address=?", (address,)
        ).fetchone()
        if row:
            return dict(row)
        path = self._db_path_for(address, prefer_default=prefer_default)
        now = time.time()
        self.conn.execute(
            """INSERT INTO wallet_profiles(address,db_path,size_mode,bankroll_usd,created_at,last_used_at)
               VALUES(?,?,?,?,?,?)""",
            (address, path, mode, float(bankroll_usd), now, now),
        )
        self.conn.commit()
        return dict(self.conn.execute(
            "SELECT * FROM wallet_profiles WHERE address=?", (address,)
        ).fetchone())

    def get(self, address: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM wallet_profiles WHERE address=?", (str(address).lower(),)
        ).fetchone()
        return dict(row) if row else None

    def active(self) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT value FROM profile_meta WHERE key='active_wallet'"
        ).fetchone()
        return self.get(row["value"]) if row else None

    def set_active(self, address: str) -> None:
        address = str(address or "").strip().lower()
        if not self.get(address):
            raise ValueError("Кошелёк сначала нужно добавить в список.")
        now = time.time()
        self.conn.execute(
            "INSERT OR REPLACE INTO profile_meta(key,value) VALUES('active_wallet',?)",
            (address,),
        )
        self.conn.execute(
            "UPDATE wallet_profiles SET last_used_at=? WHERE address=?",
            (now, address),
        )
        self.conn.commit()

    def set_mode(self, address: str, mode: str) -> None:
        if mode not in _MODES:
            raise ValueError("Неизвестный режим размера сделки.")
        self.conn.execute(
            "UPDATE wallet_profiles SET size_mode=? WHERE address=?",
            (mode, str(address).lower()),
        )
        self.conn.commit()

    @staticmethod
    def _history_summary(db_path: str, wallet: str = "") -> dict[str, Any]:
        summary = {
            "realized": 0.0, "unrealized": None, "total_pnl": None,
            "equity": None, "initial": 0.0, "cash": 0.0,
            "fills": 0, "open_positions": 0,
        }
        if not Path(db_path).exists():
            return summary
        try:
            uri = "file:" + db_path.replace("?", "%3F") + "?mode=ro"
            conn = sqlite3.connect(uri, uri=True, timeout=1.0)
            try:
                row = conn.execute(
                    "SELECT v FROM kv WHERE k='portfolio:paper'"
                ).fetchone()
                if row:
                    raw = json.loads(row[0])
                    portfolio = raw.get("portfolio", raw) if isinstance(raw, dict) else {}
                    summary["realized"] = float(portfolio.get("realized") or 0)
                    summary["initial"] = float(portfolio.get("initial_cash") or 0)
                    summary["cash"] = float(portfolio.get("cash") or 0)
                    reserved = float(portfolio.get("reserved") or 0)
                    markets = portfolio.get("markets") or {}
                    marks = {}
                    for mark in (raw.get("marks") or []) if isinstance(raw, dict) else []:
                        if not isinstance(mark, dict):
                            continue
                        try:
                            slug = str(mark.get("slug") or "")
                            outcome = str(mark.get("outcome") or "")
                            bid = float(mark.get("best_bid"))
                            updated_at = float(mark.get("updated_at") or 0)
                        except (TypeError, ValueError):
                            continue
                        if slug and outcome and 0 <= bid <= 1 and updated_at > 0:
                            marks[(slug, outcome)] = (bid, updated_at)

                    mark_value = 0.0
                    marks_fresh = True
                    now = time.time()
                    open_count = 0
                    for slug, market in markets.items():
                        if market.get("closed"):
                            continue
                        for outcome, lot in (market.get("outcomes") or {}).items():
                            shares = float(lot.get("shares") or 0)
                            if shares <= 0:
                                continue
                            open_count += 1
                            mark = marks.get((slug, outcome))
                            if mark is None or max(0.0, now - mark[1]) > 30:
                                marks_fresh = False
                                continue
                            mark_value += shares * mark[0]
                    summary["open_positions"] = open_count
                    if marks_fresh:
                        equity = summary["cash"] + reserved + mark_value
                        unrealized = equity - summary["initial"] - summary["realized"]
                        summary["equity"] = equity
                        summary["unrealized"] = unrealized
                        summary["total_pnl"] = summary["realized"] + unrealized
                row = conn.execute(
                    "SELECT COUNT(*) FROM copies WHERE mode='paper' AND wallet=? AND status IN ('FILLED','PARTIAL')",
                    (wallet.lower(),),
                ).fetchone()
                summary["fills"] = int(row[0] or 0) if row else 0
            finally:
                conn.close()
        except (sqlite3.Error, ValueError, TypeError, AttributeError):
            pass
        return summary

    def list_profiles(self) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM wallet_profiles ORDER BY last_used_at DESC, created_at ASC"
        ).fetchall()
        profiles = []
        for row in rows:
            profile = dict(row)
            profile["history"] = self._history_summary(profile["db_path"], profile["address"])
            profiles.append(profile)
        return profiles
