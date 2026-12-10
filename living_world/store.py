"""Versioned, single-writer SQLite checkpoints for isolated Living Worlds."""

from __future__ import annotations

import json
import hashlib
import fcntl
import sqlite3
import zlib
from contextlib import closing, contextmanager
from pathlib import Path

from .engine import FORMAT_VERSION, World, canonical
from .history import BATCH, KEEP, empty, extend


class WorldStore:
    def __init__(self, path: Path, world_id: str):
        self.path = Path(path)
        self.world_id = world_id
        if not world_id.startswith("lw-"):
            raise ValueError("Living World ID required")
        if any(part in {"genesis-multiworld", "genesis"} for part in self.path.resolve().parts):
            raise ValueError("legacy production paths are forbidden")
        self._writer_fd = None
        self._verified_blocks = {}

    @contextmanager
    def writer(self):
        """Hold one cross-process writer lease for a whole run, not one save."""
        if self._writer_fd is not None:
            yield self
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with (self.path.with_suffix(self.path.suffix + ".writer.lock")).open("a+") as lock:
            try:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise RuntimeError("another writer owns this world") from exc
            self._writer_fd = lock
            try:
                yield self
            finally:
                self._writer_fd = None
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)

    def _connect(self) -> sqlite3.Connection:
        con = sqlite3.connect(self.path, timeout=10)
        con.execute("PRAGMA busy_timeout=10000")
        con.execute("PRAGMA journal_mode=DELETE")
        con.execute("PRAGMA synchronous=FULL")
        return con

    def initialize(self, world: World) -> None:
        with self.writer():
            if self.path.exists() or world.state["world_id"] != self.world_id:
                raise FileExistsError("checkpoint already exists or world ID differs")
            with closing(self._connect()) as con, con:
                con.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
                con.execute("CREATE TABLE checkpoint (singleton INTEGER PRIMARY KEY CHECK(singleton=1), tick INTEGER NOT NULL, simulated_through_utc TEXT NOT NULL, state BLOB NOT NULL, sha256 TEXT NOT NULL)")
                con.executemany("INSERT INTO meta VALUES (?,?)", [
                    ("format_version", str(FORMAT_VERSION)), ("world_id", self.world_id),
                    ("mode", world.state["mode"]),
                ])
                if "archived_history" in world.state:
                    con.execute("CREATE TABLE history_partition (kind TEXT NOT NULL, first_index INTEGER NOT NULL, count INTEGER NOT NULL, records BLOB NOT NULL, sha256 TEXT NOT NULL, PRIMARY KEY(kind,first_index))")
                state = self._save_con(con, world)
            world.state = state

    def _verify_history(self, con, expected, *, cold=False):
        """Read/hash every blob; reuse record commitments only for identical blocks.

        Cache entries bind compressed bytes, stored header/hash AND incoming rolling
        commitment. A cold load always decodes/recomputes everything. The cache is
        process-local, never persisted, and replaced only after a successful scan.
        This saves JSON/per-record hashing, not O(archive bytes) reads or retention.
        """
        summaries, verified = empty(), {}
        for kind, first, count, blob, digest in con.execute(
                "SELECT kind,first_index,count,records,sha256 FROM history_partition ORDER BY kind,first_index"):
            if kind not in summaries or first != summaries[kind]['count'] or count != BATCH[kind]:
                raise ValueError("history partition gap or invalid header")
            key = (kind, first)
            signature = (count, digest, hashlib.sha256(blob).hexdigest(), summaries[kind]['sha256'])
            cached = None if cold else self._verified_blocks.get(key)
            if cached is not None and cached[0] == signature:
                result = dict(cached[1])
            else:
                raw = zlib.decompress(blob)
                if hashlib.sha256(raw).hexdigest() != digest:
                    raise ValueError("history partition hash mismatch")
                records = json.loads(raw)
                if len(records) != count:
                    raise ValueError("history partition count mismatch")
                result = extend(summaries[kind], records)
            summaries[kind] = result
            verified[key] = (signature, dict(result))
        if summaries != expected:
            raise ValueError("history commitment mismatch")
        self._verified_blocks = verified

    def history_records(self, kind):
        """Verified full history materialized for small offline callers."""
        return list(self.iter_history_records(kind))

    def iter_history_records(self, kind):
        """Verify full history then stream blocks in one read transaction.

        Fully consume or close the iterator to release the SQLite connection.
        This bounds export memory, not the O(total history) verification cost.
        """
        if kind not in BATCH:
            raise ValueError("invalid history kind")
        with closing(self._connect()) as con:
            con.execute('BEGIN')
            world = self._load_con(con)
            if 'archived_history' in world.state:
                for (blob,) in con.execute('SELECT records FROM history_partition WHERE kind=? ORDER BY first_index', (kind,)):
                    yield from json.loads(zlib.decompress(blob))
            yield from world.state[kind]

    def _save_con(self, con: sqlite3.Connection, world: World) -> dict:
        if world.state["world_id"] != self.world_id:
            raise ValueError("world ID mismatch")
        # Save owns the writer/engine lock. Serialization only reads actor/terrain
        # objects; detach only metadata that partition compaction actually mutates.
        # Tail slices and the top-level state are replaced only after COMMIT.
        snapshot = world.snapshot()
        if 'archived_history' in snapshot:
            snapshot['archived_history'] = {kind: dict(summary) for kind, summary
                                            in snapshot['archived_history'].items()}
        archive = snapshot.get('archived_history')
        if archive is not None:
            # The caller must own exactly the persisted prefix. No truncation,
            # duplicate archived appends or in-memory pruning.
            self._verify_history(con, archive)
            for kind, size in BATCH.items():
                amount = max(0, (len(snapshot[kind]) - KEEP[kind]) // size) * size
                for offset in range(0, amount, size):
                    records = snapshot[kind][offset:offset + size]
                    raw_partition = canonical(records)
                    first = archive[kind]['count']
                    con.execute('INSERT INTO history_partition VALUES (?,?,?,?,?)',
                                (kind, first, size, zlib.compress(raw_partition, 6), hashlib.sha256(raw_partition).hexdigest()))
                    archive[kind] = extend(archive[kind], records)
                snapshot[kind] = snapshot[kind][amount:]
        raw = canonical(snapshot)
        digest = hashlib.sha256(raw).hexdigest()
        con.execute(
            "INSERT INTO checkpoint VALUES (1,?,?,?,?) ON CONFLICT(singleton) DO UPDATE SET tick=excluded.tick,simulated_through_utc=excluded.simulated_through_utc,state=excluded.state,sha256=excluded.sha256",
            (world.state["tick"], world.state["simulated_through_utc"], zlib.compress(raw, 6), digest),
        )
        return {k: v for k, v in snapshot.items() if k != "rng_state"}

    def save(self, world: World) -> None:
        with self.writer():
            if not self.path.exists():
                raise FileNotFoundError(self.path)
            with closing(self._connect()) as con, con:
                metadata = dict(con.execute("SELECT key,value FROM meta"))
                if metadata != {"format_version": str(FORMAT_VERSION), "world_id": self.world_id, "mode": world.state["mode"]}:
                    raise ValueError("checkpoint metadata mismatch")
                state = self._save_con(con, world)
            world.state = state

    def load(self) -> World:
        if not self.path.exists():
            raise FileNotFoundError(self.path)
        with closing(self._connect()) as con:
            con.execute('BEGIN')
            return self._load_con(con)

    def _load_con(self, con):
        metadata = dict(con.execute("SELECT key,value FROM meta"))
        if metadata.get("world_id") != self.world_id or metadata.get("format_version") != str(FORMAT_VERSION):
            raise ValueError("wrong world or unsupported format")
        tick, through, blob, digest = con.execute("SELECT tick,simulated_through_utc,state,sha256 FROM checkpoint WHERE singleton=1").fetchone()
        raw = zlib.decompress(blob)
        if hashlib.sha256(raw).hexdigest() != digest:
            raise ValueError("checkpoint hash mismatch")
        snapshot = json.loads(raw)
        if snapshot["tick"] != tick or snapshot["simulated_through_utc"] != through or snapshot["mode"] != metadata["mode"]:
            raise ValueError("checkpoint header mismatch")
        world = World.restore(snapshot)
        if 'archived_history' in snapshot:
            self._verify_history(con, snapshot['archived_history'], cold=True)
        return world

    def integrity(self) -> str:
        with closing(self._connect()) as con:
            return con.execute("PRAGMA integrity_check").fetchone()[0]
