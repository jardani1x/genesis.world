"""Explicit isolated init/run/serve commands for Living World."""

from __future__ import annotations

import argparse
import json
from datetime import datetime, timezone
from pathlib import Path

from .pressure import gate
from .engine import World
from .server import LivingServer
from .store import WorldStore


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["init", "run", "serve", "check"])
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--world-id", required=True)
    parser.add_argument("--mode", choices=["live", "research"], default="research")
    parser.add_argument("--seed", type=int, default=13001)
    parser.add_argument("--crop-seconds", type=float, default=3600)
    parser.add_argument("--population", type=int, choices=range(1, 51), default=1)
    parser.add_argument("--controller", choices=["authored_reference", "authored_forager"], default="authored_reference")
    parser.add_argument("--regrowth-seconds", type=float)
    parser.add_argument("--chunks", type=int, choices=[1, 2], default=1, help="chunks across: 2 enables four 16x16 chunks and durable history")
    parser.add_argument("--shelter-seconds", type=float, default=86400, help="seconds from full condition to broken; fixture overrides are not live defaults")
    parser.add_argument("--history-limit", type=int, default=100_000)
    parser.add_argument("--steps", type=int, default=100)
    parser.add_argument("--port", type=int, default=8877)
    args = parser.parse_args()
    store = WorldStore(args.db, args.world_id)
    if args.command == "init":
        world = World(args.world_id, args.seed, datetime.now(timezone.utc), mode=args.mode, crop_seconds=args.crop_seconds, history_limit=args.history_limit, population=args.population, controller=args.controller, regrowth_seconds=args.regrowth_seconds, chunks=args.chunks, partition_history=args.chunks == 2, shelter_seconds=args.shelter_seconds)
        store.initialize(world)
    elif args.command == "run":
        with store.writer():
            world = store.load()
            if world.state["mode"] != "research":
                raise ValueError("accelerated run is forbidden for live worlds")
            if not (0 <= args.steps <= 100_000):
                raise ValueError("step count outside bounded range")
            gate()
            try:
                for index in range(args.steps):
                    if index % 100 == 0:
                        gate()
                        if "archived_history" in world.state:
                            store.save(world)
                    world.step()
                gate()
            except RuntimeError:
                world.state["paused_reason"] = "host_pressure_gate"
                raise
            finally:
                store.save(world)
    elif args.command == "serve":
        server = LivingServer("127.0.0.1", args.port, store)
        try:
            server.start_simulation()
            print(f"Living World localhost observer: http://127.0.0.1:{args.port}", flush=True)
            server.serve_forever(poll_interval=0.2)
        except KeyboardInterrupt:
            pass
        finally:
            server.stop_simulation()
            server.server_close()
        return
    else:
        world = store.load()
    print(json.dumps({
        "world_id": world.state["world_id"], "mode": world.state["mode"],
        "tick": world.state["tick"], "stage": world.agent["stage"],
        "digest": world.digest(), "integrity": store.integrity(),
    }, sort_keys=True))


if __name__ == "__main__":
    main()
