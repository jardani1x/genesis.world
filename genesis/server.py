"""Dependency-free web/API server and simulation worker for Genesis."""
from __future__ import annotations

import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import os
from pathlib import Path
import signal
import threading
import time
from urllib.parse import urlsplit

from genesis import __version__
from genesis.engine import World
from genesis.persistence import SnapshotStore

LOG = logging.getLogger("genesis")
STATIC_DIR = Path(__file__).resolve().parent.parent / "static"


def env_int(key: str, default: int) -> int:
    return int(os.getenv(key, str(default)))


def env_float(key: str, default: float) -> float:
    return float(os.getenv(key, str(default)))


class SimulationRunner:
    def __init__(self, store: SnapshotStore):
        self.store = store
        state = store.load()
        if state:
            self.world = World.from_state(state)
            LOG.info("Resumed saved world at tick %d with %d organisms", self.world.tick, len(self.world.creatures))
        else:
            self.world = World(
                seed=env_int("GENESIS_SEED", 2026),
                initial_grazers=env_int("GENESIS_INITIAL_GRAZERS", 160),
                initial_hunters=env_int("GENESIS_INITIAL_HUNTERS", 14),
                population_cap=env_int("GENESIS_MAX_CREATURES", 500),
            )
            self.save()
            LOG.info("Created new Genesis world with seed %d", self.world.seed)
        self.tps = min(10.0, max(0.25, env_float("GENESIS_TPS", 2.0)))
        self.save_interval = min(3600.0, max(10.0, env_float("GENESIS_SAVE_INTERVAL", 60.0)))
        self._stop = threading.Event()
        self._worker = threading.Thread(target=self._run, name="genesis-simulation", daemon=True)

    def start(self) -> None:
        self._worker.start()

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
                    LOG.exception("Fatal simulation error: pausing to avoid corrupting state")
                    with self.world.lock:
                        self.world.paused = True
            if time.monotonic() - last_saved >= self.save_interval:
                try:
                    self.save()
                    last_saved = time.monotonic()
                except Exception:
                    LOG.exception("Saving world failed")
            remaining = max(0.0, 1.0 / self.tps - (time.monotonic() - start))
            self._stop.wait(remaining if not self.world.paused else max(remaining, 0.2))

    def stop(self) -> None:
        self._stop.set()
        self._worker.join(timeout=10)
        self.save()
        LOG.info("Genesis saved on shutdown at tick %d", self.world.tick)


class GenesisHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], runner: SimulationRunner):
        self.runner = runner
        self.admin_token = os.getenv("GENESIS_ADMIN_TOKEN", "")
        super().__init__(address, GenesisHandler)


class GenesisHandler(BaseHTTPRequestHandler):
    server: GenesisHTTPServer
    protocol_version = "HTTP/1.1"

    def log_message(self, format_string: str, *args: object) -> None:
        if not self.path.startswith("/api/world"):
            LOG.info("HTTP %s - %s", self.client_address[0], format_string % args)

    def _send(self, status: int, data: bytes, content_type: str, cache: str = "no-store") -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", cache)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'")
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, status: int, payload: dict) -> None:
        self._send(status, json.dumps(payload, separators=(",", ":"), allow_nan=False).encode("utf-8"), "application/json; charset=utf-8")

    def do_GET(self) -> None:
        path = urlsplit(self.path).path
        if path == "/api/health":
            self._json(200, {"status": "ok", "version": __version__, "tick": self.server.runner.world.tick})
            return
        if path == "/api/world":
            self._json(200, self.server.runner.world.public_state(self.server.runner.tps))
            return
        if path == "/api/save-status":
            self._json(200, self.server.runner.store.status())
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
            return
        self._json(404, {"error": "Not found"})

    def do_POST(self) -> None:
        if urlsplit(self.path).path != "/api/control":
            self._json(404, {"error": "Not found"})
            return
        token = self.server.admin_token
        auth = self.headers.get("Authorization", "")
        if not token or not hmac.compare_digest(auth, "Bearer " + token):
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
                with self.server.runner.world.lock:
                    self.server.runner.world.paused = True
            elif action == "resume":
                with self.server.runner.world.lock:
                    self.server.runner.world.paused = False
            elif action == "speed":
                value = float(data["value"])
                if not (0.25 <= value <= 10.0):
                    raise ValueError("TPS must be between 0.25 and 10")
                self.server.runner.tps = value
            elif action == "save":
                self.server.runner.save()
            else:
                self._json(400, {"error": "Unknown control action"})
                return
        except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
            self._json(400, {"error": str(exc)})
            return
        self._json(200, {"ok": True, "paused": self.server.runner.world.paused, "tps": self.server.runner.tps})


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    data_dir = Path(os.getenv("GENESIS_DATA_DIR", "/data"))
    store = SnapshotStore(data_dir / "genesis.sqlite3")
    runner = SimulationRunner(store)
    host = os.getenv("GENESIS_BIND", "0.0.0.0")
    port = env_int("GENESIS_PORT_INTERNAL", 8765)
    server = GenesisHTTPServer((host, port), runner)

    def on_signal(signum: int, frame: object) -> None:
        LOG.info("Received signal %s; shutting down", signum)
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, on_signal)
    signal.signal(signal.SIGTERM, on_signal)
    runner.start()
    LOG.info("Genesis %s listening on http://%s:%d", __version__, host, port)
    try:
        server.serve_forever(poll_interval=0.2)
    finally:
        runner.stop()
        server.server_close()


if __name__ == "__main__":
    main()
