"""SQLite history. The portfolio snapshot is the source of truth across restarts."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import threading
import fcntl
import time
from decimal import Decimal
from typing import Any


# Columns the current code writes or reads. An older database is missing
# some of them. ALTER TABLE ADD COLUMN is the only change we make: rows
# stay, and each new column has a default so existing inserts keep working.
_ADDED_COLUMNS: dict[str, dict[str, str]] = {
    "fills": {
        "wallet": "TEXT NOT NULL DEFAULT " + "''",
        "order_id": "TEXT NOT NULL DEFAULT ''",
        "placed_at": "TEXT NOT NULL DEFAULT ''",
        "queue_ahead": "TEXT NOT NULL DEFAULT ''",
        "book": "TEXT NOT NULL DEFAULT ''",
        "model_fair": "TEXT NOT NULL DEFAULT ''",
    },
    "merges": {
        "wallet": "TEXT NOT NULL DEFAULT " + "''",
        "pnl": "TEXT NOT NULL DEFAULT '0'",
        "tx": "TEXT NOT NULL DEFAULT ''",
    },
    "resolutions": {
        "pnl": "TEXT NOT NULL DEFAULT '0'",
        "payout": "TEXT NOT NULL DEFAULT '0'",
    },
    "copies": {
        "wallet": "TEXT NOT NULL DEFAULT " + "''",
        "event_id": "TEXT NOT NULL DEFAULT ''",
        "execution_at": "REAL",
        "execution_lag_s": "REAL",
        "total_lag_s": "REAL",
        "decision_at": "REAL",
        "filled_at": "REAL",
    },
    "equity_points": {"realized": "TEXT NOT NULL DEFAULT '0'"},
}

# Old names that mean the same thing. Copied once into the new column so
# history written before the rewrite is still visible. Never the other way.
_BACKFILL: tuple[tuple[str, str, str], ...] = (
    ("fills", "order_id", "tx_or_order_id"),
    ("merges", "pnl", "locked_pnl"),
    ("merges", "tx", "tx_hash"),
    ("resolutions", "pnl", "net_pnl"),
    ("resolutions", "payout", "total_payout"),
    ("equity_points", "realized", "realized_net_pnl"),
)


class Ledger:
    def __init__(self, db_path: str, *, acquire_process_lock: bool = False, scope_wallet: str = "") -> None:
        self.db_path = db_path
        self.scope_wallet = str(scope_wallet or "").strip().lower()
        parent = os.path.dirname(os.path.abspath(db_path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._lock = threading.Lock()
        self._process_lock_file = None
        self._process_lock_path = os.path.abspath(db_path) + ".lock"
        # Engine instances acquire this before any schema migration, snapshot
        # load, or one-time PAPER reset. Standalone Ledger tests/tools can opt out.
        if acquire_process_lock:
            self.acquire_process_lock()
        try:
            self.conn = sqlite3.connect(db_path, check_same_thread=False)
            self.conn.row_factory = sqlite3.Row
            self.added_columns: list[str] = []
            self._init()
        except Exception:
            self.release_process_lock()
            raise

    def _copy_key(self, name: str, mode: str) -> str:
        suffix = f":{self.scope_wallet}" if self.scope_wallet else ""
        return f"{name}:{mode}{suffix}"

    def _init(self) -> None:
        with self._lock:
            self.conn.executescript(
                """
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS kv (
                    k TEXT PRIMARY KEY,
                    v TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS fills (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts REAL NOT NULL,
                    mode TEXT NOT NULL,
                    slug TEXT NOT NULL,
                    condition_id TEXT NOT NULL,
                    asset TEXT NOT NULL,
                    timeframe TEXT NOT NULL,
                    outcome TEXT NOT NULL,
                    role TEXT NOT NULL,
                    shares TEXT NOT NULL,
                    price TEXT NOT NULL,
                    notional TEXT NOT NULL,
                    fee TEXT NOT NULL,
                    order_id TEXT DEFAULT '',
                    placed_at TEXT DEFAULT '',
                    queue_ahead TEXT DEFAULT '',
                    book TEXT DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS merges (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts REAL NOT NULL,
                    mode TEXT NOT NULL,
                    slug TEXT NOT NULL,
                    pairs TEXT NOT NULL,
                    pnl TEXT NOT NULL,
                    tx TEXT DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS resolutions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts REAL NOT NULL,
                    mode TEXT NOT NULL,
                    slug TEXT NOT NULL,
                    condition_id TEXT NOT NULL,
                    asset TEXT NOT NULL,
                    timeframe TEXT NOT NULL,
                    winner TEXT NOT NULL,
                    pnl TEXT NOT NULL,
                    payout TEXT NOT NULL,
                    UNIQUE(mode, slug)
                );
                CREATE TABLE IF NOT EXISTS copies (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts REAL NOT NULL,
                    mode TEXT NOT NULL,
                    slug TEXT NOT NULL,
                    tx TEXT NOT NULL,
                    event_id TEXT NOT NULL DEFAULT '',
                    wallet_ts REAL NOT NULL,
                    detected_at REAL NOT NULL,
                    lag_s REAL NOT NULL,
                    side TEXT NOT NULL,
                    outcome TEXT NOT NULL,
                    wallet_size TEXT NOT NULL,
                    wallet_price TEXT NOT NULL,
                    scale TEXT NOT NULL,
                    scaled_size TEXT NOT NULL,
                    carry TEXT NOT NULL,
                    status TEXT NOT NULL,
                    reason TEXT NOT NULL DEFAULT '',
                    our_size TEXT NOT NULL DEFAULT '',
                    our_price TEXT NOT NULL DEFAULT '',
                    fee TEXT NOT NULL DEFAULT '',
                    slippage TEXT NOT NULL DEFAULT '',
                    levels TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS journal (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    entry_id TEXT NOT NULL UNIQUE,
                    ts REAL NOT NULL,
                    mode TEXT NOT NULL,
                    op TEXT NOT NULL,
                    source TEXT NOT NULL DEFAULT '',
                    slug TEXT NOT NULL DEFAULT '',
                    data TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS journal_mode_seq ON journal(mode, seq);
                CREATE TABLE IF NOT EXISTS copy_events (
                    event_id TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    wallet TEXT NOT NULL DEFAULT '',
                    kind TEXT NOT NULL DEFAULT '',
                    side TEXT NOT NULL DEFAULT '',
                    slug TEXT NOT NULL DEFAULT '',
                    outcome TEXT NOT NULL DEFAULT '',
                    token_id TEXT NOT NULL DEFAULT '',
                    tx TEXT NOT NULL DEFAULT '',
                    wallet_size TEXT NOT NULL DEFAULT '',
                    wallet_price TEXT NOT NULL DEFAULT '',
                    trade_ts REAL NOT NULL DEFAULT 0,
                    detected_at REAL NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'PENDING',
                    reason TEXT NOT NULL DEFAULT '',
                    batch_id TEXT NOT NULL DEFAULT '',
                    updated_at REAL NOT NULL DEFAULT 0,
                    PRIMARY KEY (mode, wallet, event_id)
                );
                CREATE INDEX IF NOT EXISTS copy_events_detected ON copy_events(mode, wallet, detected_at);
                CREATE TABLE IF NOT EXISTS equity_points (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts REAL NOT NULL,
                    mode TEXT NOT NULL,
                    equity TEXT NOT NULL,
                    cash TEXT NOT NULL,
                    realized TEXT NOT NULL
                );
                """
            )
            self._migrate_locked()
            self.conn.commit()

    def acquire_process_lock(self) -> None:
        """Hold an OS advisory lock so only one bot process owns this ledger.

        The lock is on a sibling file, not the SQLite database itself; it is
        released by the kernel if Railway kills the process.
        """
        if self._process_lock_file is not None:
            return
        handle = open(self._process_lock_path, "a+", encoding="utf-8")
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            handle.close()
            raise RuntimeError(
                f"another PolyBot process already owns database {self.db_path}"
            ) from exc
        handle.seek(0)
        handle.truncate()
        handle.write(f"pid={os.getpid()}\n")
        handle.flush()
        self._process_lock_file = handle

    def release_process_lock(self) -> None:
        handle = self._process_lock_file
        if handle is None:
            return
        self._process_lock_file = None
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()

    def close(self) -> None:
        with self._lock:
            try:
                self.conn.close()
            finally:
                self.release_process_lock()

    def backup_and_reset_paper_history(self, reset_id: str) -> dict[str, Any]:
        """Back up the complete SQLite database, then start a fresh PAPER ledger once.

        The reset marker is committed with the deletions. Re-deploys/restarts
        with the same reset_id are therefore idempotent and never erase new trades.
        """
        reset_id = str(reset_id or "").strip()
        if not reset_id:
            raise ValueError("reset_id is required")
        with self._lock:
            marker = self.conn.execute(
                "SELECT v FROM kv WHERE k = ?", ("paper_history_reset_id",)
            ).fetchone()
            if marker and str(marker["v"]) == reset_id:
                return {"reset": False, "already_applied": True, "backup_path": None, "counts": {}}

            # The backup is stored beside the live database on the same
            # persistent volume. Refuse the reset before creating a partial
            # backup if the volume cannot hold a full SQLite snapshot.
            page_count = int(self.conn.execute("PRAGMA page_count").fetchone()[0])
            page_size = int(self.conn.execute("PRAGMA page_size").fetchone()[0])
            backup_bytes = page_count * page_size
            free_bytes = shutil.disk_usage(os.path.dirname(os.path.abspath(self.db_path))).free
            reserve_bytes = 16 * 1024 * 1024
            if free_bytes < backup_bytes + reserve_bytes:
                raise RuntimeError(
                    "insufficient free space for safe PAPER backup: "
                    f"need at least {backup_bytes + reserve_bytes} bytes, have {free_bytes}"
                )

            stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
            backup_path = f"{self.db_path}.pre-reset-{stamp}.sqlite3"
            suffix = 1
            while os.path.exists(backup_path):
                backup_path = f"{self.db_path}.pre-reset-{stamp}-{suffix}.sqlite3"
                suffix += 1

            # SQLite's online backup API includes committed WAL content and
            # leaves the live database open. Never overwrite an earlier backup.
            backup_conn = sqlite3.connect(backup_path)
            try:
                self.conn.backup(backup_conn)
                integrity = backup_conn.execute("PRAGMA integrity_check").fetchone()
                if not integrity or integrity[0] != "ok":
                    raise RuntimeError(f"backup integrity check failed: {integrity[0] if integrity else 'no result'}")
            except Exception:
                backup_conn.close()
                # A failed/incomplete backup is not a valid recovery point and
                # must not consume the remaining volume space on the next boot.
                try:
                    os.remove(backup_path)
                except OSError:
                    pass
                raise
            else:
                backup_conn.close()

            tables = ("fills", "merges", "resolutions", "copies", "equity_points", "journal", "copy_events")
            counts: dict[str, int] = {}
            try:
                self.conn.execute("BEGIN IMMEDIATE")
                for table in tables:
                    counts[table] = int(
                        self.conn.execute(
                            f"SELECT COUNT(*) FROM {table} WHERE mode = ?", ("paper",)
                        ).fetchone()[0]
                    )
                    self.conn.execute(f"DELETE FROM {table} WHERE mode = ?", ("paper",))
                self.conn.execute(
                    "DELETE FROM kv WHERE k IN (?, ?, ?, ?) "
                    "OR k LIKE 'copy:paper:%' "
                    "OR k LIKE 'copy_pending:paper:%' "
                    "OR k LIKE 'copy_agg:paper:%' "
                    "OR k LIKE 'wallet_positions_imported:paper:%'",
                    ("portfolio:paper", "copy:paper", "copy_pending:paper", "copy_agg:paper"),
                )
                reset_at = time.time()
                self.conn.execute(
                    "INSERT INTO kv(k, v) VALUES(?, ?) "
                    "ON CONFLICT(k) DO UPDATE SET v = excluded.v",
                    ("paper_history_reset_id", reset_id),
                )
                self.conn.execute(
                    "INSERT INTO kv(k, v) VALUES(?, ?) "
                    "ON CONFLICT(k) DO UPDATE SET v = excluded.v",
                    ("paper_history_reset_at", str(reset_at)),
                )
                self.conn.commit()
            except Exception:
                self.conn.rollback()
                raise

            return {
                "reset": True,
                "already_applied": False,
                "backup_path": backup_path,
                "counts": counts,
                "reset_at": reset_at,
            }

    def vacuum(self) -> None:
        """Give the space of deleted rows back to the disk (after a reset)."""
        with self._lock:
            self.conn.commit()
            self.conn.execute("VACUUM")

    def paper_history_reset_at(self) -> float:
        """Timestamp cutoff for distinguishing pre-reset wallet history."""
        with self._lock:
            row = self.conn.execute(
                "SELECT v FROM kv WHERE k = ?", ("paper_history_reset_at",)
            ).fetchone()
        try:
            return float(row["v"]) if row else 0.0
        except (TypeError, ValueError):
            return 0.0

    def _migrate_locked(self) -> None:
        """Add columns an older file does not have. Never drops or rewrites rows."""
        added: list[str] = []
        for table, columns in _ADDED_COLUMNS.items():
            have = {row["name"] for row in self.conn.execute(f"PRAGMA table_info({table})")}
            for name, declaration in columns.items():
                if name in have:
                    continue
                self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {declaration}")
                added.append(f"{table}.{name}")
        for table, new_name, old_name in _BACKFILL:
            have = {row["name"] for row in self.conn.execute(f"PRAGMA table_info({table})")}
            if new_name not in have or old_name not in have:
                continue
            self.conn.execute(
                f"""
                UPDATE {table}
                SET {new_name} = CAST({old_name} AS TEXT)
                WHERE {new_name} IN ('', '0')
                  AND {old_name} IS NOT NULL
                  AND CAST({old_name} AS TEXT) NOT IN ('', '0', '0.0')
                """
            )
        self.added_columns = added

    def _insert(self, table: str, values: dict[str, Any], suffix: str = "") -> None:
        """Insert, filling any older NOT NULL column this statement does not set.

        Pre-rewrite tables require reason, fair_prob, locked_pnl, net_pnl and
        similar columns. Adding the new names is not enough: an INSERT that
        omits a NOT NULL column with no default is rejected. The old value is
        left untouched; we only supply a zero or an empty string so the new
        write can land beside it.
        """
        info = list(self.conn.execute(f"PRAGMA table_info({table})"))
        row = dict(values)
        for col in info:
            name = col["name"]
            if name in row or col["pk"]:
                continue
            if col["notnull"] and col["dflt_value"] is None:
                declared = (col["type"] or "").upper()
                numeric = any(token in declared for token in ("INT", "REAL", "NUM", "FLOA", "DOUB"))
                row[name] = 0 if numeric else ""
        columns = list(row)
        placeholders = ", ".join("?" for _ in columns)
        names = ", ".join(columns)
        self.conn.execute(
            f"INSERT INTO {table} ({names}) VALUES ({placeholders}) {suffix}",
            [row[name] for name in columns],
        )

    def _write_journal_locked(self, mode: str, entries: list[dict] | None) -> None:
        """Append journal entries inside the caller's open transaction."""
        for entry in entries or []:
            self.conn.execute(
                "INSERT INTO journal(entry_id, ts, mode, op, source, slug, data) VALUES(?,?,?,?,?,?,?)",
                (
                    str(entry["id"]), float(entry.get("ts") or time.time()), mode,
                    str(entry.get("op") or ""), str(entry.get("source") or ""),
                    str(entry.get("slug") or ""), json.dumps(entry, ensure_ascii=False),
                ),
            )

    # ---- copy event inbox ----------------------------------------------------
    # One row per observed source event, inserted before the event can be
    # executed. INSERT OR IGNORE makes observation idempotent across polls and
    # restarts; ``status`` records the final fate of every event.

    _EVENT_STATUSES = ("PENDING", "QUEUED", "EXECUTED", "PARTIAL", "SKIPPED", "FAILED")

    def _insert_events_locked(self, mode: str, events: list[dict] | None) -> None:
        now = time.time()
        for event in events or []:
            self.conn.execute(
                """
                INSERT OR IGNORE INTO copy_events(event_id, mode, wallet, kind, side, slug, outcome,
                    token_id, tx, wallet_size, wallet_price, trade_ts, detected_at, status, updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,'PENDING',?)
                """,
                (
                    str(event["event_id"]), mode, self.scope_wallet, str(event.get("kind") or ""),
                    str(event.get("side") or ""), str(event.get("slug") or ""),
                    str(event.get("outcome") or ""), str(event.get("token_id") or ""),
                    str(event.get("tx") or ""), str(event.get("wallet_size") or ""),
                    str(event.get("wallet_price") or ""), float(event.get("trade_ts") or 0),
                    float(event.get("detected_at") or now), now,
                ),
            )

    def _set_event_status_locked(self, mode: str, event_id: str, status: str, reason: str = "",
                                 batch_id: str = "") -> None:
        if not event_id:
            return
        if status not in self._EVENT_STATUSES:
            raise ValueError(f"unknown event status {status}")
        self.conn.execute(
            "UPDATE copy_events SET status = ?, reason = ?, batch_id = ?, updated_at = ? "
            "WHERE mode = ? AND wallet = ? AND event_id = ?",
            (status, str(reason or "")[:300], str(batch_id or ""), time.time(), mode,
             self.scope_wallet, event_id),
        )

    def set_event_status(self, mode: str, event_id: str, status: str, reason: str = "",
                         batch_id: str = "") -> None:
        with self._lock, self.conn:
            self._set_event_status_locked(mode, event_id, status, reason, batch_id)

    def recent_event_ids(self, mode: str, limit: int = 20000) -> list[str]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT event_id FROM copy_events WHERE mode = ? AND wallet = ? "
                "ORDER BY detected_at DESC, rowid DESC LIMIT ?",
                (mode, self.scope_wallet, int(limit)),
            ).fetchall()
        return [str(row[0]) for row in reversed(rows)]

    def event_fates(self, mode: str, since: float | None = None) -> dict[str, int]:
        sql = "SELECT status, COUNT(*) FROM copy_events WHERE mode = ? AND wallet = ?"
        args: list[Any] = [mode, self.scope_wallet]
        if since is not None:
            sql += " AND detected_at >= ?"
            args.append(float(since))
        sql += " GROUP BY status"
        with self._lock:
            rows = self.conn.execute(sql, args).fetchall()
        return {str(row[0]): int(row[1]) for row in rows}

    def events(self, mode: str, *, status: str | None = None, limit: int = 50,
               since: float | None = None) -> list[dict]:
        sql = "SELECT * FROM copy_events WHERE mode = ? AND wallet = ?"
        args: list[Any] = [mode, self.scope_wallet]
        if status:
            sql += " AND status = ?"
            args.append(status)
        if since is not None:
            sql += " AND detected_at >= ?"
            args.append(float(since))
        sql += " ORDER BY detected_at DESC, rowid DESC LIMIT ?"
        args.append(int(limit))
        with self._lock:
            rows = self.conn.execute(sql, args).fetchall()
        return [dict(row) for row in rows]

    def skip_reasons(self, mode: str, since: float | None = None, limit: int = 8) -> list[tuple[str, int]]:
        sql = ("SELECT reason, COUNT(*) AS n FROM copy_events WHERE mode = ? AND wallet = ? "
               "AND status IN ('SKIPPED','FAILED')")
        args: list[Any] = [mode, self.scope_wallet]
        if since is not None:
            sql += " AND detected_at >= ?"
            args.append(float(since))
        sql += " GROUP BY reason ORDER BY n DESC LIMIT ?"
        args.append(int(limit))
        with self._lock:
            rows = self.conn.execute(sql, args).fetchall()
        return [(str(row[0]), int(row[1])) for row in rows]

    def append_journal(self, mode: str, entries: list[dict]) -> None:
        with self._lock, self.conn:
            self._write_journal_locked(mode, entries)

    def journal_count(self, mode: str) -> int:
        with self._lock:
            row = self.conn.execute("SELECT COUNT(*) FROM journal WHERE mode = ?", (mode,)).fetchone()
        return int(row[0])

    def journal_entries(self, mode: str, after_seq: int = 0, limit: int | None = None) -> list[tuple[int, dict]]:
        """(seq, entry) pairs in commit order, starting after ``after_seq``."""
        sql = "SELECT seq, data FROM journal WHERE mode = ? AND seq > ? ORDER BY seq ASC"
        args: list[Any] = [mode, int(after_seq)]
        if limit is not None:
            sql += " LIMIT ?"
            args.append(int(limit))
        with self._lock:
            rows = self.conn.execute(sql, args).fetchall()
        out: list[tuple[int, dict]] = []
        for row in rows:
            try:
                out.append((int(row["seq"]), json.loads(row["data"])))
            except (TypeError, ValueError):
                out.append((int(row["seq"]), {"id": f"corrupt-{row['seq']}", "op": "CORRUPT"}))
        return out

    def wallet_positions_imported(self, mode: str, wallet: str) -> bool:
        key = f"wallet_positions_imported:{mode}:{wallet.lower()}"
        with self._lock:
            row = self.conn.execute("SELECT v FROM kv WHERE k = ?", (key,)).fetchone()
        return bool(row)

    def save_wallet_positions_import(
        self, mode: str, wallet: str, portfolio: dict, summary: dict[str, Any],
        journal: list[dict] | None = None,
    ) -> None:
        """Commit the opening portfolio and its import marker atomically."""
        key = f"wallet_positions_imported:{mode}:{wallet.lower()}"
        with self._lock, self.conn:
            self._write_journal_locked(mode, journal)
            self.conn.execute(
                "INSERT INTO kv(k, v) VALUES(?, ?) ON CONFLICT(k) DO UPDATE SET v = excluded.v",
                (f"portfolio:{mode}", json.dumps(portfolio, ensure_ascii=False)),
            )
            self.conn.execute(
                "INSERT INTO kv(k, v) VALUES(?, ?) ON CONFLICT(k) DO UPDATE SET v = excluded.v",
                (key, json.dumps(summary, ensure_ascii=False)),
            )

    def save_portfolio(self, mode: str, blob: dict, journal: list[dict] | None = None) -> None:
        with self._lock, self.conn:
            self._write_journal_locked(mode, journal)
            self.conn.execute(
                "INSERT INTO kv(k, v) VALUES(?, ?) ON CONFLICT(k) DO UPDATE SET v = excluded.v",
                (f"portfolio:{mode}", json.dumps(blob)),
            )

    def save_copy_checkpoint(
        self, mode: str, portfolio: dict, copy: dict | None, pending: list[dict],
        journal: list[dict] | None = None, events: list[dict] | None = None,
    ) -> None:
        """Commit related snapshots together, so a restart cannot mix generations.

        ``copy`` None keeps the stored copy blob: the multi-megabyte seen-id
        state is flushed on its own slower cadence.
        """
        values = [(f"portfolio:{mode}", portfolio),
                  (self._copy_key("copy_pending", mode), pending)]
        if copy is not None:
            values.append((self._copy_key("copy", mode), copy))
        with self._lock, self.conn:
            self._write_journal_locked(mode, journal)
            self._insert_events_locked(mode, events)
            for key, value in values:
                self.conn.execute(
                    "INSERT INTO kv(k, v) VALUES(?, ?) ON CONFLICT(k) DO UPDATE SET v = excluded.v",
                    (key, json.dumps(value, ensure_ascii=False)),
                )

    def load_portfolio(self, mode: str) -> dict | None:
        with self._lock:
            row = self.conn.execute("SELECT v FROM kv WHERE k = ?", (f"portfolio:{mode}",)).fetchone()
        if not row:
            return None
        try:
            return json.loads(row["v"])
        except (TypeError, ValueError):
            return None

    def save_copy(self, mode: str, blob: dict) -> None:
        """Seen wallet events live apart from the portfolio: they are large."""
        with self._lock:
            self.conn.execute(
                "INSERT INTO kv(k, v) VALUES(?, ?) ON CONFLICT(k) DO UPDATE SET v = excluded.v",
                (self._copy_key("copy", mode), json.dumps(blob)),
            )
            self.conn.commit()

    def save_copy_pending(self, mode: str, rows: list[dict]) -> None:
        """Pending wallet events are tiny and are written much more often.

        Losing them in a crash would lose a fill the wallet really made, so
        they get their own key and a short cadence instead of riding along
        with the multi-megabyte seen-id list.
        """
        with self._lock:
            self.conn.execute(
                "INSERT INTO kv(k, v) VALUES(?, ?) ON CONFLICT(k) DO UPDATE SET v = excluded.v",
                (self._copy_key("copy_pending", mode), json.dumps(rows, ensure_ascii=False)),
            )
            self.conn.commit()

    def load_copy_pending(self, mode: str) -> list[dict]:
        with self._lock:
            row = self.conn.execute(
                "SELECT v FROM kv WHERE k = ?", (self._copy_key("copy_pending", mode),)
            ).fetchone()
        if not row:
            return []
        try:
            rows = json.loads(row["v"])
        except (TypeError, ValueError):
            return []
        return [item for item in rows if isinstance(item, dict)] if isinstance(rows, list) else []

    def load_copy(self, mode: str) -> dict | None:
        with self._lock:
            row = self.conn.execute("SELECT v FROM kv WHERE k = ?", (self._copy_key("copy", mode),)).fetchone()
        if not row:
            return None
        try:
            return json.loads(row["v"])
        except (TypeError, ValueError):
            return None

    def model_edge_report(self, mode: str, since: float = 0.0) -> list[dict[str, Any]]:
        """Fills of settled markets grouped by how far under the model they were bought.

        Edge = model probability of the bought side at the print minus the
        price. Profit of a fill is held to the official result (a merged
        pair settles the same way). Fills without a model value are skipped.
        """
        buckets = (("дороже оценки модели", None, 0.0), ("0–3¢ дешевле модели", 0.0, 0.03),
                   ("3–8¢ дешевле", 0.03, 0.08), ("8¢+ дешевле", 0.08, None))
        acc = {name: [0.0, 0.0, 0] for name, _, _ in buckets}
        with self._lock:
            rows = self.conn.execute(
                """
                SELECT f.outcome, f.price, f.shares, f.model_fair, r.winner
                FROM fills f JOIN resolutions r ON r.mode = f.mode AND r.slug = f.slug
                WHERE f.mode = ? AND f.ts >= ? AND f.model_fair != '' AND r.winner IN ('Up', 'Down')
                """,
                (mode, float(since)),
            ).fetchall()
        for row in rows:
            try:
                price, shares, fair = float(row["price"]), float(row["shares"]), float(row["model_fair"])
            except (TypeError, ValueError):
                continue
            edge = fair - price
            spent = price * shares
            pnl = (shares - spent) if row["outcome"] == row["winner"] else -spent
            for name, lo, hi in buckets:
                if (lo is None or edge >= lo) and (hi is None or edge < hi):
                    acc[name][0] += spent
                    acc[name][1] += pnl
                    acc[name][2] += 1
                    break
        return [{"bucket": name, "spent": round(v[0], 2), "pnl": round(v[1], 2), "fills": v[2]}
                for name, v in acc.items()]

    def record_fill(self, **row: Any) -> None:
        with self._lock:
            self._insert(
                "fills",
                {
                    "ts": row.get("ts", time.time()),
                    "mode": row["mode"],
                    "wallet": self.scope_wallet,
                    "slug": row["slug"],
                    "condition_id": row["condition_id"],
                    "asset": row["asset"],
                    "timeframe": row["timeframe"],
                    "outcome": row["outcome"],
                    "role": row["role"],
                    "shares": str(row["shares"]),
                    "price": str(row["price"]),
                    "notional": str(row["notional"]),
                    "fee": str(row["fee"]),
                    "order_id": row.get("order_id", ""),
                    "placed_at": str(row.get("placed_at", "")),
                    "queue_ahead": str(row.get("queue_ahead", "")),
                    "book": str(row.get("book", "")),
                    "model_fair": str(row.get("model_fair", "")),
                },
            )
            self.conn.commit()

    def record_merge(self, **row: Any) -> None:
        with self._lock:
            self._insert(
                "merges",
                {
                    "ts": time.time(),
                    "mode": row["mode"],
                    "wallet": self.scope_wallet,
                    "slug": row["slug"],
                    "pairs": str(row["pairs"]),
                    "pnl": str(row["pnl"]),
                    "tx": row.get("tx", ""),
                },
            )
            self.conn.commit()

    def record_resolution(self, *, overwrite: bool = False, **row: Any) -> None:
        """One row per market. ``overwrite`` replaces a provisional result.


        A flat book can be reported with winner "MERGE" before the wallet
        redeems. The later official redeem has the real winner and the same
        money, so it must be able to replace the placeholder instead of being
        dropped by the unique constraint.
        """
        winner = str(row.get("winner") or "").strip()
        if not winner or winner.lower() in ("none", "null", "unknown"):
            raise ValueError(f"refusing resolution without a verified winner: {winner!r}")
        suffix = (
            """
            ON CONFLICT(mode, slug) DO UPDATE SET
                ts = excluded.ts,
                winner = excluded.winner,
                pnl = excluded.pnl,
                payout = excluded.payout,
                condition_id = excluded.condition_id
            """
            if overwrite
            else """
            ON CONFLICT(mode, slug) DO NOTHING
            """
        )
        values = {
            "ts": time.time(),
            "mode": row["mode"],
            "slug": row["slug"],
            "condition_id": row["condition_id"],
            "asset": row["asset"],
            "timeframe": row["timeframe"],
            "winner": row["winner"],
            "pnl": str(row["pnl"]),
            "payout": str(row["payout"]),
        }
        with self._lock:
            try:
                self._insert("resolutions", values, suffix)
            except sqlite3.OperationalError:
                # A very old file can lack UNIQUE(mode, slug). Then ON CONFLICT
                # is rejected; a plain insert is the best that file allows.
                try:
                    self._insert("resolutions", values, "")
                except sqlite3.IntegrityError:
                    pass
            self.conn.commit()

    def record_equity(self, *, mode: str, equity: str, cash: str, realized: str) -> None:
        with self._lock:
            self._insert(
                "equity_points",
                {"ts": time.time(), "mode": mode, "equity": equity, "cash": cash, "realized": realized},
            )
            self.conn.commit()

    def load_settings(self) -> dict[str, Any]:
        """Operator settings changed from Telegram; they override env defaults."""
        with self._lock:
            row = self.conn.execute("SELECT v FROM kv WHERE k = 'runtime_settings'").fetchone()
        if not row:
            return {}
        try:
            value = json.loads(row["v"])
        except (TypeError, ValueError):
            return {}
        return value if isinstance(value, dict) else {}

    def save_settings(self, settings: dict[str, Any]) -> None:
        with self._lock, self.conn:
            self.conn.execute(
                "INSERT INTO kv(k, v) VALUES('runtime_settings', ?) "
                "ON CONFLICT(k) DO UPDATE SET v = excluded.v",
                (json.dumps(settings, ensure_ascii=False),),
            )

    def get_flag(self, key: str) -> bool:
        with self._lock:
            row = self.conn.execute("SELECT v FROM kv WHERE k = ?", (f"flag:{key}",)).fetchone()
        return bool(row) and row["v"] == "1"

    def set_flag(self, key: str, value: bool) -> None:
        with self._lock, self.conn:
            self.conn.execute(
                "INSERT INTO kv(k, v) VALUES(?, ?) ON CONFLICT(k) DO UPDATE SET v = excluded.v",
                (f"flag:{key}", "1" if value else "0"),
            )

    def max_drawdown(self, mode: str) -> dict[str, Any]:
        """Largest peak-to-trough fall of recorded equity points."""
        with self._lock:
            rows = self.conn.execute(
                "SELECT ts, equity FROM equity_points WHERE mode = ? ORDER BY id ASC", (mode,)
            ).fetchall()
        peak = None
        worst = 0.0
        worst_pct = 0.0
        current = 0.0
        for row in rows:
            try:
                value = float(row["equity"])
            except (TypeError, ValueError):
                continue
            if peak is None or value > peak:
                peak = value
            fall = peak - value
            if fall > worst:
                worst = fall
                worst_pct = 100.0 * fall / peak if peak else 0.0
            current = fall
        return {
            "max_usd": round(worst, 2),
            "max_pct": round(worst_pct, 2),
            "current_usd": round(current, 2),
            "current_pct": round(100.0 * current / peak, 2) if peak else 0.0,
            "points": len(rows),
            "peak": round(peak, 2) if peak is not None else None,
        }

    def resolution_averages(self, mode: str) -> dict[str, Any]:
        with self._lock:
            row = self.conn.execute(
                """
                SELECT AVG(CASE WHEN CAST(pnl AS REAL) > 0 THEN CAST(pnl AS REAL) END) AS avg_win,
                       AVG(CASE WHEN CAST(pnl AS REAL) < 0 THEN CAST(pnl AS REAL) END) AS avg_loss,
                       MAX(CAST(pnl AS REAL)) AS best, MIN(CAST(pnl AS REAL)) AS worst
                FROM resolutions WHERE mode = ?
                """,
                (mode,),
            ).fetchone()
        return {key: (round(float(row[key]), 2) if row[key] is not None else None)
                for key in ("avg_win", "avg_loss", "best", "worst")}

    def load_aggregates(self, mode: str) -> list[dict]:
        with self._lock:
            row = self.conn.execute(
                "SELECT v FROM kv WHERE k = ?", (self._copy_key("copy_agg", mode),)
            ).fetchone()
        if not row:
            return []
        try:
            value = json.loads(row["v"])
        except (TypeError, ValueError):
            return []
        return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []

    def save_aggregation(self, mode: str, buckets: list[dict], pending: list[dict],
                         fates: dict[str, tuple[str, str, str]]) -> None:
        """Move events into aggregation buckets atomically with the queue."""
        with self._lock, self.conn:
            for event_id, fate in fates.items():
                self._set_event_status_locked(mode, event_id, *fate)
            for key, value in ((self._copy_key("copy_agg", mode), buckets),
                               (self._copy_key("copy_pending", mode), pending)):
                self.conn.execute(
                    "INSERT INTO kv(k, v) VALUES(?, ?) ON CONFLICT(k) DO UPDATE SET v = excluded.v",
                    (key, json.dumps(value, ensure_ascii=False)),
                )

    def record_copy(self, **row: Any) -> None:
        with self._lock, self.conn:
            self._write_journal_locked(row["mode"], row.get("journal"))
            fate = row.get("event_fate")
            if fate:
                self._set_event_status_locked(row["mode"], row.get("event_id", ""), *fate)
            for member_id, member_fate in (row.get("member_fates") or {}).items():
                self._set_event_status_locked(row["mode"], member_id, *member_fate)
            for extra in row.get("extra_rows") or []:
                self._insert("copies", self._copy_values({**extra, "mode": row["mode"]}))
            self._insert("copies", self._copy_values(row))
            self._record_copy_details_locked(row)

    def _copy_values(self, row: dict) -> dict:
        return {
            "ts": row.get("ts", time.time()),
            "mode": row["mode"],
            "wallet": self.scope_wallet,
            "slug": row["slug"],
            "tx": row.get("tx", ""),
            "event_id": row.get("event_id", ""),
            "wallet_ts": row.get("wallet_ts", 0),
            "detected_at": row.get("detected_at", 0),
            "lag_s": row.get("lag_s", 0),
            "execution_at": row.get("execution_at"),
            "execution_lag_s": row.get("execution_lag_s"),
            "total_lag_s": row.get("total_lag_s"),
            "side": row.get("side", ""),
            "outcome": row.get("outcome", ""),
            "wallet_size": str(row.get("wallet_size", "")),
            "wallet_price": str(row.get("wallet_price", "")),
            "scale": str(row.get("scale", "")),
            "scaled_size": str(row.get("scaled_size", "")),
            "carry": str(row.get("carry", "")),
            "status": row.get("status", ""),
            "reason": row.get("reason", ""),
            "our_size": str(row.get("our_size", "")),
            "our_price": str(row.get("our_price", "")),
            "fee": str(row.get("fee", "")),
            "slippage": str(row.get("slippage", "")),
            "levels": row.get("levels", ""),
            "decision_at": row.get("decision_at"),
            "filled_at": row.get("filled_at"),
        }

    def _record_copy_details_locked(self, row: dict) -> None:
        for fill in row.get("detail_fills") or []:
            detail = dict(fill)
            detail.setdefault("wallet", self.scope_wallet)
            self._insert("fills", detail)
        if row.get("detail_merge"):
            detail_merge = dict(row["detail_merge"])
            detail_merge.setdefault("wallet", self.scope_wallet)
            self._insert("merges", detail_merge)
        if row.get("detail_resolution"):
            winner = str(row["detail_resolution"].get("winner") or "").strip()
            if not winner or winner.lower() in ("none", "null", "unknown"):
                raise ValueError(f"refusing copy resolution without a verified winner: {winner!r}")
            self._insert("resolutions", row["detail_resolution"], """
                ON CONFLICT(mode, slug) DO UPDATE SET ts=excluded.ts,
                winner=excluded.winner, pnl=excluded.pnl, payout=excluded.payout,
                condition_id=excluded.condition_id
            """)
        checkpoint = row.get("checkpoint")
        if checkpoint is not None:
            for key, value in checkpoint.items():
                self.conn.execute(
                    "INSERT INTO kv(k, v) VALUES(?, ?) ON CONFLICT(k) DO UPDATE SET v = excluded.v",
                    (key, json.dumps(value, ensure_ascii=False)),
                )

    def copied_redemptions(self, mode: str, slug: str) -> list[tuple[str, str]]:
        with self._lock:
            sql = "SELECT our_size, our_price FROM copies WHERE mode=? AND slug=? AND side='REDEEM' AND status IN ('FILLED','PARTIAL')"
            args: list[Any] = [mode, slug]
            if self.scope_wallet:
                sql += " AND wallet=?"
                args.append(self.scope_wallet)
            rows = self.conn.execute(sql, args).fetchall()
        return [(row[0], row[1]) for row in rows]

    def applied_events(self, mode: str, limit: int = 4000) -> list[str]:
        """Wallet events that already produced a copied fill.

        Used for compatibility with snapshots written by older versions.
        New copy results commit their portfolio checkpoint with the copy row.
        """
        with self._lock:
            wallet_filter = " AND wallet = ?" if self.scope_wallet else ""
            args: list[Any] = [mode]
            if self.scope_wallet:
                args.append(self.scope_wallet)
            args.append(int(limit))
            rows = self.conn.execute(
                f"""
                SELECT event_id FROM (
                    SELECT event_id, id FROM copies
                    WHERE mode = ? AND event_id != '' AND status IN ('FILLED', 'PARTIAL'){wallet_filter}
                    ORDER BY id DESC LIMIT ?
                ) ORDER BY id ASC
                """,
                args,
            ).fetchall()
        return [str(row["event_id"]) for row in rows if row["event_id"]]

    def copies(self, mode: str, since: float | None = None, limit: int | None = None) -> list[dict]:
        """Copy rows, oldest first. ``limit`` takes the newest N, not the first N."""
        where = " WHERE mode = ?"
        args: list[Any] = [mode]
        if self.scope_wallet:
            where += " AND wallet = ?"
            args.append(self.scope_wallet)
        if since is not None:
            where += " AND wallet_ts >= ?"
            args.append(since)
        if limit is None:
            sql = f"SELECT * FROM copies{where} ORDER BY id ASC"
        else:
            # A plain LIMIT on an ASC query returned the oldest rows forever,
            # so a busy wallet's panel froze on its first day. Take the newest
            # rows, then present them oldest first.
            sql = (
                "SELECT * FROM ("
                f"SELECT * FROM copies{where} ORDER BY id DESC LIMIT ?"
                ") ORDER BY id ASC"
            )
            args.append(int(limit))
        with self._lock:
            rows = self.conn.execute(sql, args).fetchall()
        return [dict(r) for r in rows]

    def copies_filtered(self, mode: str, *, kind: str = "all", since: float | None = None,
                        limit: int = 10, offset: int = 0) -> tuple[list[dict], int]:
        """Newest-first copy rows for the history screen, plus the total count.

        kind: all | exec | part | skip | err
        """
        where = " WHERE mode = ?"
        args: list[Any] = [mode]
        if self.scope_wallet:
            where += " AND wallet = ?"
            args.append(self.scope_wallet)
        if since is not None:
            where += " AND ts >= ?"
            args.append(float(since))
        if kind == "exec":
            where += " AND status = 'FILLED'"
        elif kind == "part":
            where += " AND status = 'PARTIAL'"
        elif kind == "skip":
            where += " AND status = 'SKIPPED' AND reason NOT LIKE 'error:%'"
        elif kind == "err":
            where += " AND status = 'SKIPPED' AND reason LIKE 'error:%'"
        with self._lock:
            total = int(self.conn.execute(f"SELECT COUNT(*) FROM copies{where}", args).fetchone()[0])
            rows = self.conn.execute(
                f"SELECT * FROM copies{where} ORDER BY id DESC LIMIT ? OFFSET ?",
                [*args, int(limit), int(offset)],
            ).fetchall()
        return [dict(r) for r in rows], total

    def activity_feed(self, mode: str, *, kind: str = "all", since: float | None = None,
                      limit: int = 10, offset: int = 0) -> tuple[list[dict], int]:
        """Maker history newest first: fills, merges and market results.

        kind: all | fill | merge | result
        """
        parts = []
        args: list[Any] = []
        cond = " AND ts >= ?" if since is not None else ""
        if kind in ("all", "fill"):
            parts.append(f"SELECT 'fill' AS kind, ts, slug, outcome, shares, price, notional AS amount, "
                         f"fee, '' AS winner, '' AS pnl, model_fair AS model FROM fills WHERE mode = ?{cond}")
            args += [mode] + ([float(since)] if since is not None else [])
        if kind in ("all", "merge"):
            parts.append(f"SELECT 'merge' AS kind, ts, slug, '' AS outcome, pairs AS shares, '1' AS price, "
                         f"pairs AS amount, '0' AS fee, '' AS winner, pnl, '' AS model FROM merges WHERE mode = ?{cond}")
            args += [mode] + ([float(since)] if since is not None else [])
        if kind in ("all", "result"):
            parts.append(f"SELECT 'result' AS kind, ts, slug, '' AS outcome, '' AS shares, '' AS price, "
                         f"payout AS amount, '0' AS fee, winner, pnl, '' AS model FROM resolutions WHERE mode = ?{cond}")
            args += [mode] + ([float(since)] if since is not None else [])
        if not parts:
            return [], 0
        union = " UNION ALL ".join(parts)
        with self._lock:
            total = int(self.conn.execute(f"SELECT COUNT(*) FROM ({union})", args).fetchone()[0])
            rows = self.conn.execute(
                f"SELECT * FROM ({union}) ORDER BY ts DESC LIMIT ? OFFSET ?", [*args, int(limit), int(offset)]
            ).fetchall()
        return [dict(r) for r in rows], total

    def wallet_copy_counts(self, mode: str) -> dict[str, dict[str, int]]:
        """Per source wallet: copied rows by status (statistics per wallet)."""
        with self._lock:
            rows = self.conn.execute(
                "SELECT wallet, status, COUNT(*) FROM copies WHERE mode = ? GROUP BY wallet, status",
                (mode,),
            ).fetchall()
        out: dict[str, dict[str, int]] = {}
        for wallet, status, count in rows:
            out.setdefault(str(wallet), {})[str(status)] = int(count)
        return out

    def fills(self, mode: str, since: float | None = None, limit: int | None = None) -> list[dict]:
        """Every fill, oldest first. ``limit`` None means the whole table."""
        sql = "SELECT * FROM fills WHERE mode = ?"
        args: list[Any] = [mode]
        if self.scope_wallet:
            sql += " AND wallet = ?"
            args.append(self.scope_wallet)
        if since is not None:
            sql += " AND ts >= ?"
            args.append(since)
        sql += " ORDER BY id ASC"
        if limit is not None:
            sql += " LIMIT ?"
            args.append(int(limit))
        with self._lock:
            rows = self.conn.execute(sql, args).fetchall()
        return [dict(r) for r in rows]

    def recent_fills(self, mode: str, limit: int = 40) -> list[dict]:
        with self._lock:
            sql = "SELECT * FROM fills WHERE mode = ?"
            args: list[Any] = [mode]
            if self.scope_wallet:
                sql += " AND wallet = ?"
                args.append(self.scope_wallet)
            sql += " ORDER BY id DESC LIMIT ?"
            args.append(limit)
            rows = self.conn.execute(sql, args).fetchall()
        return [dict(r) for r in rows]

    def recent_merges(self, mode: str, limit: int = 20) -> list[dict]:
        with self._lock:
            sql = "SELECT * FROM merges WHERE mode = ?"
            args: list[Any] = [mode]
            if self.scope_wallet:
                sql += " AND wallet = ?"
                args.append(self.scope_wallet)
            sql += " ORDER BY id DESC LIMIT ?"
            args.append(limit)
            rows = self.conn.execute(sql, args).fetchall()
        return [dict(r) for r in rows]

    def recent_resolutions(self, mode: str, limit: int = 30) -> list[dict]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM resolutions WHERE mode = ? ORDER BY id DESC LIMIT ?", (mode, limit)
            ).fetchall()
        return [dict(r) for r in rows]

    def app_summary(self, mode: str, markets: int = 40, fills_since: float = 0.0,
                    equity_points: int = 400) -> dict[str, Any]:
        """Read-only data for the live app, from the raw tables.

        * ``markets``: the last N markets with every fill, merge and result
          folded per side (not cut by a recent-fills limit);
        * ``equity``: the whole balance history thinned to about
          ``equity_points`` points (first and last always kept);
        * ``fills``: every fill after ``fills_since`` (for chart markers).
        """
        scope = " AND wallet = ?" if self.scope_wallet else ""
        sargs: list[Any] = [self.scope_wallet] if self.scope_wallet else []
        with self._lock:
            slugs = [r[0] for r in self.conn.execute(
                "SELECT slug FROM (SELECT slug, MAX(ts) AS t FROM fills WHERE mode = ?" + scope +
                " GROUP BY slug UNION ALL SELECT slug, MAX(ts) FROM resolutions WHERE mode = ? GROUP BY slug)"
                " GROUP BY slug ORDER BY MAX(t) DESC LIMIT ?",
                [mode, *sargs, mode, int(markets)]).fetchall()]
            out: dict[str, dict[str, Any]] = {}
            if slugs:
                marks = ",".join("?" * len(slugs))
                for r in self.conn.execute(
                        "SELECT slug, outcome, COUNT(*) AS n, MIN(ts) AS t0, MAX(ts) AS t1, shares, price, notional, fee"
                        " FROM fills WHERE mode = ?" + scope + f" AND slug IN ({marks}) GROUP BY id",
                        [mode, *sargs, *slugs]).fetchall():
                    m = out.setdefault(r["slug"], {"slug": r["slug"], "sides": {}, "fills": 0, "first_ts": r["t0"],
                                                   "last_ts": r["t1"], "merged": "0", "merge_pnl": "0",
                                                   "winner": None, "payout": None, "pnl": None, "resolved_ts": None})
                    side = m["sides"].setdefault(r["outcome"], {"shares": Decimal(0), "cost": Decimal(0), "fills": 0})
                    side["shares"] += Decimal(str(r["shares"]))
                    side["cost"] += Decimal(str(r["notional"])) + Decimal(str(r["fee"] or 0))
                    side["fills"] += 1
                    m["fills"] += 1
                    m["first_ts"] = min(m["first_ts"], r["t0"])
                    m["last_ts"] = max(m["last_ts"], r["t1"])
                blank = {"sides": {}, "fills": 0, "first_ts": None, "last_ts": None, "merged": "0", "merge_pnl": "0",
                         "winner": None, "payout": None, "pnl": None, "resolved_ts": None}
                for r in self.conn.execute(
                        "SELECT slug, pairs, pnl FROM merges WHERE mode = ?" + scope + f" AND slug IN ({marks})",
                        [mode, *sargs, *slugs]).fetchall():
                    m = out.setdefault(r["slug"], {"slug": r["slug"], **blank})
                    m["merged"] = str(Decimal(m["merged"]) + Decimal(str(r["pairs"])))
                    m["merge_pnl"] = str(Decimal(m["merge_pnl"]) + Decimal(str(r["pnl"] or 0)))
                for r in self.conn.execute(
                        f"SELECT slug, winner, payout, pnl, ts FROM resolutions WHERE mode = ? AND slug IN ({marks})",
                        [mode, *slugs]).fetchall():
                    m = out.setdefault(r["slug"], {"slug": r["slug"], **blank})
                    m.update(winner=r["winner"], payout=str(r["payout"]), pnl=str(r["pnl"]), resolved_ts=r["ts"])
            n = self.conn.execute("SELECT COUNT(*) FROM equity_points WHERE mode = ?", (mode,)).fetchone()[0]
            step = max(1, -(-int(n) // max(2, int(equity_points))))
            eq = [dict(r) for r in self.conn.execute(
                "SELECT ts, equity, realized FROM (SELECT ts, equity, realized, id,"
                " ROW_NUMBER() OVER (ORDER BY id) AS k, COUNT(*) OVER () AS c FROM equity_points WHERE mode = ?)"
                " WHERE (k - 1) % ? = 0 OR k = c ORDER BY id", (mode, step)).fetchall()]
            fills = [dict(r) for r in self.conn.execute(
                "SELECT id, ts, slug, outcome, shares, price, notional FROM fills WHERE mode = ?" + scope +
                " AND ts >= ? ORDER BY id DESC LIMIT 600", [mode, *sargs, float(fills_since)]).fetchall()]
        def _start(slug: str) -> float:
            try:
                return float(slug.rsplit("-", 1)[-1])
            except ValueError:
                return 0.0

        rows = []
        for slug in sorted(slugs, key=_start, reverse=True):   # newest market first
            m = out.get(slug)
            if m is None:
                continue
            m["sides"] = {k: {"shares": str(v["shares"]), "cost": str(v["cost"]), "fills": v["fills"],
                              "avg": str((v["cost"] / v["shares"]).quantize(Decimal("0.0001"))) if v["shares"] else "0"}
                          for k, v in m["sides"].items()}
            m["cost"] = str(sum((Decimal(v["cost"]) for v in m["sides"].values()), Decimal(0)))
            rows.append(m)
        return {"markets": rows, "equity": eq, "equity_total_points": int(n), "fills": fills[::-1]}

    def equity_anchor(self, mode: str, cutoff_ts: float) -> dict | None:
        """Return the equity point at/before a cutoff, or the first point if history is shorter.

        This query is deliberately independent of equity_series(limit=180), which is
        a chart window and must never be used as a seven-day accounting baseline.
        """
        with self._lock:
            row = self.conn.execute(
                """
                SELECT ts, equity FROM equity_points
                WHERE mode = ? AND ts <= ?
                ORDER BY ts DESC LIMIT 1
                """,
                (mode, cutoff_ts),
            ).fetchone()
            if row is None:
                row = self.conn.execute(
                    """
                    SELECT ts, equity FROM equity_points
                    WHERE mode = ?
                    ORDER BY ts ASC LIMIT 1
                    """,
                    (mode,),
                ).fetchone()
        return dict(row) if row is not None else None

    def equity_series(self, mode: str, limit: int = 180) -> list[dict]:
        with self._lock:
            rows = self.conn.execute(
                """
                SELECT ts, equity, cash, realized FROM (
                    SELECT * FROM equity_points WHERE mode = ? ORDER BY id DESC LIMIT ?
                ) ORDER BY id ASC
                """,
                (mode, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def audit_export(self, mode: str) -> dict[str, Any]:
        """Return a consistent, read-only export of the financial journal.

        The export intentionally excludes credentials and unrelated kv values.
        A SQLite read transaction gives all journal tables one database snapshot.
        """
        tables = ("fills", "copies", "merges", "resolutions", "equity_points", "journal")
        with self._lock:
            self.conn.execute("BEGIN")
            try:
                rows: dict[str, list[dict[str, Any]]] = {}
                schema: dict[str, list[dict[str, Any]]] = {}
                for table in tables:
                    rows[table] = [
                        dict(row) for row in self.conn.execute(
                            f"SELECT * FROM {table} WHERE mode = ? ORDER BY "
                            + ("seq" if table == "journal" else "id") + " ASC", (mode,)
                        ).fetchall()
                    ]
                    schema[table] = [
                        dict(row) for row in self.conn.execute(
                            f"PRAGMA table_info({table})"
                        ).fetchall()
                    ]
                kv_rows = self.conn.execute(
                    """
                    SELECT k, v FROM kv
                    WHERE k IN (?, ?, ?, ?, ?)
                       OR k LIKE ?
                       OR k LIKE ?
                       OR k LIKE ?
                    ORDER BY k
                    """,
                    (
                        f"portfolio:{mode}", self._copy_key("copy", mode),
                        self._copy_key("copy_pending", mode),
                        "paper_history_reset_id", "paper_history_reset_at",
                        f"wallet_positions_imported:{mode}:%",
                        f"copy:{mode}:%",
                        f"copy_pending:{mode}:%",
                    ),
                ).fetchall()
                metadata = {str(row["k"]): row["v"] for row in kv_rows}
                self.conn.execute("ROLLBACK")
            except Exception:
                self.conn.execute("ROLLBACK")
                raise
        return {
            "mode": mode,
            "tables": rows,
            "schema": schema,
            "metadata": metadata,
            "row_counts": {name: len(items) for name, items in rows.items()},
        }

    def stats(self, mode: str, now: float | None = None) -> dict[str, Any]:
        now = now if now is not None else time.time()
        day = now - (now % 86400)
        week = now - 7 * 86400
        with self._lock:
            fills = self.conn.execute(
                """
                SELECT COUNT(*) AS n,
                       COALESCE(SUM(CAST(notional AS REAL)), 0) AS notional,
                       COALESCE(SUM(CAST(fee AS REAL)), 0) AS fees,
                       COALESCE(SUM(CASE WHEN role = 'MAKER' THEN 1 ELSE 0 END), 0) AS makers
                FROM fills WHERE mode = ?
                """,
                (mode,),
            ).fetchone()
            resolved = self.conn.execute(
                """
                SELECT COUNT(*) AS n,
                       COALESCE(SUM(CASE WHEN CAST(pnl AS REAL) > 0 THEN 1 ELSE 0 END), 0) AS wins,
                       COALESCE(SUM(CAST(pnl AS REAL)), 0) AS pnl,
                       COALESCE(SUM(CASE WHEN ts >= ? THEN CAST(pnl AS REAL) ELSE 0 END), 0) AS today,
                       COALESCE(SUM(CASE WHEN ts >= ? THEN CAST(pnl AS REAL) ELSE 0 END), 0) AS week
                FROM resolutions WHERE mode = ?
                """,
                (day, week, mode),
            ).fetchone()
            merges = self.conn.execute(
                "SELECT COUNT(*) AS n, COALESCE(SUM(CAST(pnl AS REAL)), 0) AS pnl FROM merges WHERE mode = ?",
                (mode,),
            ).fetchone()
            # A merge in a window that has not resolved yet is realized cash.
            # Once the window resolves, that profit is already inside resolutions.pnl.
            open_merges = self.conn.execute(
                """
                SELECT COALESCE(SUM(CAST(m.pnl AS REAL)), 0) AS pnl,
                       COALESCE(SUM(CASE WHEN m.ts >= ? THEN CAST(m.pnl AS REAL) ELSE 0 END), 0) AS today,
                       COALESCE(SUM(CASE WHEN m.ts >= ? THEN CAST(m.pnl AS REAL) ELSE 0 END), 0) AS week
                FROM merges m
                WHERE m.mode = ?
                  AND NOT EXISTS (
                    SELECT 1 FROM resolutions r
                    WHERE r.mode = m.mode AND r.slug = m.slug
                  )
                """,
                (day, week, mode),
            ).fetchone()
        n = int(resolved["n"])
        wins = int(resolved["wins"])
        fn = int(fills["n"])
        return {
            "fills": fn,
            "maker_fills": int(fills["makers"]),
            "notional": round(float(fills["notional"]), 2),
            "fees": round(float(fills["fees"]), 4),
            "markets": n,
            "wins": wins,
            "losses": max(0, n - wins),
            "win_rate_pct": round(100.0 * wins / n, 1) if n else 0.0,
            "realized_pnl": round(float(resolved["pnl"]) + float(open_merges["pnl"]), 2),
            "today_realized": round(float(resolved["today"]) + float(open_merges["today"]), 2),
            "week_realized": round(float(resolved["week"]) + float(open_merges["week"]), 2),
            "merges": int(merges["n"]),
            "merge_pnl": round(float(merges["pnl"]), 2),
        }

    def turnover(self, mode: str, since_ts: float) -> dict[str, Any]:
        """Return on our own turnover since ``since_ts``. Rebates are separate."""
        with self._lock:
            fills = self.conn.execute(
                """
                SELECT COUNT(*) AS n, COALESCE(SUM(CAST(notional AS REAL)), 0) AS notional
                FROM fills WHERE mode = ? AND ts >= ?
                """,
                (mode, since_ts),
            ).fetchone()
            resolved = self.conn.execute(
                """
                SELECT COALESCE(SUM(CAST(pnl AS REAL)), 0) AS pnl
                FROM resolutions WHERE mode = ? AND ts >= ?
                """,
                (mode, since_ts),
            ).fetchone()
        notional = float(fills["notional"])
        pnl = float(resolved["pnl"])
        return {
            "fills": int(fills["n"]),
            "notional": round(notional, 2),
            "pnl": round(pnl, 2),
            "roi_pct": round(100.0 * pnl / notional, 2) if notional else None,
        }

    def breakdown(self, mode: str, limit: int = 12) -> list[dict]:
        with self._lock:
            rows = self.conn.execute(
                """
                SELECT asset || ' ' || timeframe AS bucket,
                       COUNT(*) AS markets,
                       SUM(CASE WHEN CAST(pnl AS REAL) > 0 THEN 1 ELSE 0 END) AS wins,
                       ROUND(SUM(CAST(pnl AS REAL)), 2) AS pnl
                FROM resolutions WHERE mode = ?
                GROUP BY asset, timeframe
                ORDER BY pnl DESC
                LIMIT ?
                """,
                (mode, limit),
            ).fetchall()
        return [dict(r) for r in rows]
