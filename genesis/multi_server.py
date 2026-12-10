"""Three persistent, independently simulated worlds behind one HTTP port."""

from __future__ import annotations

import hmac
import json
import logging
import os
from pathlib import Path
import signal
import threading
import time
from http.server import ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from genesis import __version__
from genesis.engine import ALGORITHMS, World
from genesis.persistence import SnapshotStore
from genesis.server import GenesisHandler, STATIC_DIR, env_float, env_int


LOG = logging.getLogger("genesis.multi")
WORLD_LABELS = {
    "baseline": "Original rules",
    "energy_aware": "Energy-aware foraging",
    "evolving_policy": "Evolving policy",
}


class WorldWorker:
    def __init__(self, data_root: Path, algorithm: str, seed: int):
        self.algorithm = algorithm
        self.store = SnapshotStore(data_root / algorithm / "genesis.sqlite3")
        state = self.store.load()
        if state is None:
            self.world = World(
                seed=seed,
                algorithm=algorithm,
                initial_grazers=env_int("GENESIS_INITIAL_GRAZERS", 160),
                initial_hunters=env_int("GENESIS_INITIAL_HUNTERS", 14),
                population_cap=env_int("GENESIS_MAX_CREATURES", 500),
            )
            self.save()
            LOG.info("Created %s world, seed %d", algorithm, seed)
        else:
            self.world = World.from_state(state)
            if self.world.algorithm != algorithm:
                raise RuntimeError(f"Saved {algorithm} world has algorithm {self.world.algorithm}; refusing to run")
            LOG.info("Resumed %s world at tick %d", algorithm, self.world.tick)
        self.tps = min(10.0, max(0.25, env_float("GENESIS_TPS", 2.0)))
        self.save_interval = min(3600.0, max(10.0, env_float("GENESIS_SAVE_INTERVAL", 60.0)))
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name=f"world-{algorithm}", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def save(self) -> None:
        self.store.save(self.world.serialize())

    def _run(self) -> None:
        last_saved = time.monotonic()
        while not self._stop.is_set():
            start = time.monotonic()
            if not self.world.paused:
                try:
                    self.world.step()
                except Exception:
                    LOG.exception("Fatal %s simulation error; pausing only that world", self.algorithm)
                    with self.world.lock:
                        self.world.paused = True
            if time.monotonic() - last_saved >= self.save_interval:
                try:
                    self.save()
                    last_saved = time.monotonic()
                except Exception:
                    LOG.exception("Saving %s world failed", self.algorithm)
            remaining = max(0.0, 1.0 / self.tps - (time.monotonic() - start))
            self._stop.wait(remaining if not self.world.paused else max(remaining, 0.2))

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=10)
        self.save()
        LOG.info("Saved %s world on shutdown at tick %d", self.algorithm, self.world.tick)


class MultiHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], worlds: dict[str, WorldWorker]):
        self.worlds = worlds
        self.admin_token = os.getenv("GENESIS_ADMIN_TOKEN", "")
        super().__init__(address, MultiHandler)


class MultiHandler(GenesisHandler):
    server: MultiHTTPServer

    def _selected_world(self) -> WorldWorker | None:
        selected = parse_qs(urlsplit(self.path).query).get("world", ["baseline"])
        if len(selected) != 1:
            return None
        return self.server.worlds.get(selected[0])

    def do_GET(self) -> None:
        path = urlsplit(self.path).path
        if path == "/api/health":
            self._json(200, {
                "status": "ok",
                "version": __version__,
                "tick": self.server.worlds["baseline"].world.tick,
                "worlds": {
                    name: {"tick": worker.world.tick, "paused": worker.world.paused}
                    for name, worker in self.server.worlds.items()
                },
            })
            return
        if path == "/api/worlds":
            self._json(200, {"worlds": [
                {"id": name, "label": WORLD_LABELS[name], "algorithm": name,
                 "seed": worker.world.seed, "tick": worker.world.tick,
                 "population": len(worker.world.creatures)}
                for name, worker in self.server.worlds.items()
            ]})
            return
        if path in ("/api/world", "/api/save-status"):
            worker = self._selected_world()
            if worker is None:
                self._json(404, {"error": "Unknown world"})
            elif path == "/api/world":
                self._json(200, worker.world.public_state(worker.tps))
            else:
                self._json(200, worker.store.status())
            return
        static_files = {
            "/": ("index.html", "text/html; charset=utf-8"),
            "/index.html": ("index.html", "text/html; charset=utf-8"),
            "/app.js": ("app.js", "application/javascript; charset=utf-8"),
            "/style.css": ("style.css", "text/css; charset=utf-8"),
            "/favicon.svg": ("favicon.svg", "image/svg+xml"),
        }
        if path in static_files:
            filename, content_type = static_files[path]
            self._send(200, (STATIC_DIR / filename).read_bytes(), content_type, "public, max-age=60")
        else:
            self._json(404, {"error": "Not found"})

    def do_POST(self) -> None:
        if urlsplit(self.path).path != "/api/control":
            self._json(404, {"error": "Not found"})
            return
        worker = self._selected_world()
        if worker is None:
            self._json(404, {"error": "Unknown world"})
            return
        token = self.server.admin_token
        if not token or not hmac.compare_digest(self.headers.get("Authorization", ""), "Bearer " + token):
            self._json(403, {"error": "Admin token missing or invalid"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not (0 < length <= 1024):
                self._json(413, {"error": "Invalid request body length"})
                return
            data = json.loads(self.rfile.read(length))
            action = data.get("action")
            if action == "pause":
                with worker.world.lock:
                    worker.world.paused = True
            elif action == "resume":
                with worker.world.lock:
                    worker.world.paused = False
            elif action == "speed":
                value = float(data["value"])
                if not (0.25 <= value <= 10.0):
                    raise ValueError("TPS must be between 0.25 and 10")
                worker.tps = value
            elif action == "save":
                worker.save()
            else:
                self._json(400, {"error": "Unknown control action"})
                return
        except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
            self._json(400, {"error": str(exc)})
            return
        self._json(200, {"ok": True, "world": worker.algorithm, "paused": worker.world.paused, "tps": worker.tps})


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    data_root = Path(os.getenv("GENESIS_DATA_DIR", "/data"))
    seed = env_int("GENESIS_SEED", 20261025)
    worlds = {name: WorldWorker(data_root, name, seed) for name in ALGORITHMS}
    server = MultiHTTPServer(
        (os.getenv("GENESIS_BIND", "0.0.0.0"), env_int("GENESIS_PORT_INTERNAL", 8765)), worlds
    )

    def on_signal(signum: int, frame: object) -> None:
        LOG.info("Received signal %s; shutting down", signum)
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, on_signal)
    signal.signal(signal.SIGTERM, on_signal)
    for worker in worlds.values():
        worker.start()
    LOG.info("Genesis multiworld listening with %d worlds", len(worlds))
    try:
        server.serve_forever(poll_interval=0.2)
    finally:
        for worker in worlds.values():
            worker.stop()
        server.server_close()


if __name__ == "__main__":
    main()
