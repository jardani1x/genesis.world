"""Consistent offline/local export and disposable restore proof for LW format 1."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import tempfile
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from .store import WorldStore


def _sha(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def export_local(source: WorldStore, destination: Path) -> dict:
    """SQLite online-backup API; never a raw copy of a running database."""
    if destination.exists():
        raise FileExistsError(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    checkpoint = source.load()
    with closing(sqlite3.connect(f"file:{source.path}?mode=ro", uri=True)) as src:
        with closing(sqlite3.connect(destination)) as dst:
            src.backup(dst)
    copy = WorldStore(destination, source.world_id)
    if copy.integrity() != "ok" or copy.load().digest() != checkpoint.digest():
        raise ValueError("backup content or integrity mismatch")
    result = {
        "created_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "world_id": source.world_id, "format_version": 1,
        "saved_tick": checkpoint.state["tick"],
        "simulated_through_utc": checkpoint.state["simulated_through_utc"],
        "sha256": _sha(destination), "state_sha256": checkpoint.digest(),
        "sqlite_integrity": "ok",
    }
    manifest = destination.with_suffix(destination.suffix + ".json")
    manifest.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")
    return result


def prove_restore(backup: Path, world_id: str) -> dict:
    manifest = json.loads(backup.with_suffix(backup.suffix + ".json").read_text())
    if manifest["world_id"] != world_id or _sha(backup) != manifest["sha256"]:
        raise ValueError("backup manifest mismatch")
    with tempfile.TemporaryDirectory(prefix="lw-restore-") as tmp:
        destination = Path(tmp) / "restored.sqlite3"
        with closing(sqlite3.connect(f"file:{backup}?mode=ro", uri=True)) as src:
            with closing(sqlite3.connect(destination)) as dst:
                src.backup(dst)
        restored = WorldStore(destination, world_id)
        restored_world = restored.load()
        if restored.integrity() != "ok" or restored_world.digest() != manifest["state_sha256"]:
            raise ValueError("disposable restore verification failed")
        return {
            "verdict": "PASS", "world_id": world_id,
            "restored_tick": restored_world.state["tick"],
            "state_sha256": restored_world.digest(),
            "sqlite_integrity": "ok",
        }
