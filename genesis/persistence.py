"""Durable single-snapshot SQLite persistence for Genesis.

The simulation lives in memory between periodic, transactional disk saves.
On migration, stop the container before copying the data directory.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import zlib


class SnapshotStore:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.path), timeout=15)
        conn.execute("PRAGMA busy_timeout=15000")
        conn.execute("PRAGMA journal_mode=DELETE")
        conn.execute("PRAGMA synchronous=FULL")
        return conn

    def _initialize(self) -> None:
        conn = self._connect()
        try:
            with conn:
                conn.execute(
                    """CREATE TABLE IF NOT EXISTS world_snapshot (
                        id INTEGER PRIMARY KEY CHECK (id = 1),
                        saved_at TEXT NOT NULL,
                        tick INTEGER NOT NULL,
                        payload BLOB NOT NULL
                    )"""
                )
        finally:
            conn.close()

    def load(self) -> dict | None:
        conn = self._connect()
        try:
            row = conn.execute("SELECT payload FROM world_snapshot WHERE id = 1").fetchone()
        finally:
            conn.close()
        if row is None:
            return None
        try:
            state = json.loads(zlib.decompress(row[0]).decode("utf-8"))
        except (zlib.error, ValueError, TypeError) as err:
            raise RuntimeError("Genesis snapshot is unreadable; refusing to overwrite it") from err
        if state.get("schema") != 1:
            raise RuntimeError("Genesis snapshot is from an unsupported version")
        return state

    def save(self, state: dict) -> None:
        payload = zlib.compress(json.dumps(state, separators=(",", ":"), allow_nan=False).encode("utf-8"), level=5)
        conn = self._connect()
        try:
            with conn:
                conn.execute(
                    """INSERT INTO world_snapshot (id, saved_at, tick, payload)
                    VALUES (1, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        saved_at = excluded.saved_at,
                        tick = excluded.tick,
                        payload = excluded.payload""",
                    (datetime.now(timezone.utc).isoformat(), state["tick"], payload),
                )
        finally:
            conn.close()

    def status(self) -> dict:
        conn = self._connect()
        try:
            row = conn.execute("SELECT saved_at, tick FROM world_snapshot WHERE id = 1").fetchone()
        finally:
            conn.close()
        return {"saved_at": row[0], "saved_tick": row[1]} if row else {"saved_at": None, "saved_tick": None}
