"""Localhost-only observer; browser requests never advance the simulation."""

from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .pressure import gate
from .clock import LiveDriver
from .engine import SGT, World
from .store import WorldStore

STATIC = Path(__file__).with_name("static")


def peak_rss_kib() -> int:
    for line in Path("/proc/self/status").read_text().splitlines():
        if line.startswith("VmHWM:"):
            return int(line.split()[1])
    raise RuntimeError("VmHWM unavailable")


def available_mib() -> float:
    for line in Path("/proc/meminfo").read_text().splitlines():
        if line.startswith("MemAvailable:"):
            return round(int(line.split()[1]) / 1024, 1)
    raise RuntimeError("MemAvailable unavailable")


class LivingServer(ThreadingHTTPServer):
    def __init__(self, host: str, port: int, store: WorldStore):
        if host != "127.0.0.1":
            raise ValueError("prototype may bind localhost only")
        self.writer_guard = store.writer()
        self.writer_guard.__enter__()
        self.store = store
        self.world = store.load()
        self.lock = threading.RLock()
        self.driver = LiveDriver(self.world) if self.world.state["mode"] == "live" else None
        self.started_mono = time.monotonic()
        self.started_tick = self.world.state["tick"]
        self.running = False
        self.runner: threading.Thread | None = None
        try:
            super().__init__((host, port), LivingHandler)
        except Exception:
            self.writer_guard.__exit__(None, None, None)
            raise

    def server_close(self) -> None:
        super().server_close()
        if self.writer_guard is not None:
            self.writer_guard.__exit__(None, None, None)
            self.writer_guard = None

    def start_simulation(self) -> None:
        if self.driver is None:
            return
        gate()
        self.running = True

        def loop() -> None:
            last_save = time.monotonic()
            while self.running:
                with self.lock:
                    try:
                        gate()
                    except RuntimeError:
                        self.world.state["paused_reason"] = "host_pressure_gate"
                        self.running = False
                        self.store.save(self.world)
                        break
                    self.driver.cycle()
                    if time.monotonic() - last_save >= 10:
                        self.store.save(self.world)
                        last_save = time.monotonic()
                time.sleep(0.05)

        self.runner = threading.Thread(target=loop, daemon=True)
        self.runner.start()

    def stop_simulation(self) -> None:
        self.running = False
        if self.runner:
            self.runner.join(timeout=5)
        with self.lock:
            self.store.save(self.world)

    def payload(self) -> dict:
        with self.lock:
            state = self.world.state
            at = datetime.fromisoformat(state["simulated_through_utc"])
            status = self.driver.status if self.driver else {"state": "not_applicable_research", "lag_seconds": 0.0, "steps_allowed": 0}
            return {
                "world_id": state["world_id"], "mode": state["mode"],
                "tick": state["tick"], "simulated_through_utc": state["simulated_through_utc"],
                "clock_sgt": at.astimezone(SGT).isoformat(timespec="seconds"),
                "light": self.world.light(), "recovery": status,
                "paused_reason": state["paused_reason"],
                "population": sum(a["alive"] for a in self.world.agents),
                "births": 0, "deaths": sum(not a["alive"] for a in self.world.agents),
                "agent": state["agent"], "agents": self.world.agents,
                "food_balance": self.world.food_balance(), "wood_balance": self.world.wood_balance(),
                "shelter_counts": self.world.shelter_counts(), "tiles": state["tiles"],
                "width": state["config"]["width"], "height": state["config"]["height"],
                "history": state.get("archived_history"),
                "chunks_across": state["config"].get("chunks_across", 1),
                "events": state["events"][-30:],
                "resource_trajectory": state["samples"][-60:],
                "metrics": {
                    "food_wild": sum(t["wild_food"] for t in state["tiles"]),
                    "seeds_wild": sum(t["wild_seeds"] for t in state["tiles"]),
                    "wood_wild": sum(t["wood"] for t in state["tiles"]),
                    "crop_count": sum(t["crop"] is not None for t in state["tiles"]),
                    "shelter_count": sum(t["shelter"] is not None for t in state["tiles"]),
                    "observed_tiles": len(state["agent"]["known"]),
                    "peak_rss_kib": peak_rss_kib(),
                    "host_available_mib": available_mib(),
                    "host_load1": round(os.getloadavg()[0], 2),
                    "save_age_seconds": round(max(0.0, time.time() - self.store.path.stat().st_mtime), 2),
                    "observed_tps": round((state["tick"] - self.started_tick) / max(0.001, time.monotonic() - self.started_mono), 3) if self.driver else 0.0,
                },
                "checkpoint_integrity": self.store.integrity(),
            }


class LivingHandler(BaseHTTPRequestHandler):
    server: LivingServer

    def log_message(self, fmt: str, *args: object) -> None:
        return

    def do_GET(self) -> None:
        if self.path == "/api/world":
            body = json.dumps(self.server.payload(), separators=(",", ":")).encode()
            kind = "application/json; charset=utf-8"
        elif self.path in {"/", "/index.html", "/app.js", "/style.css"}:
            name = "index.html" if self.path == "/" else self.path[1:]
            body = (STATIC / name).read_bytes()
            kind = "text/html; charset=utf-8" if name.endswith("html") else "text/javascript; charset=utf-8" if name.endswith("js") else "text/css; charset=utf-8"
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)
