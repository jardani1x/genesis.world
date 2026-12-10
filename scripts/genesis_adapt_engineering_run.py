"""One bounded, used-seed GENESIS-ADAPT engineering run; not a fitness experiment."""

from collections import Counter
import copy
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sys
import time

from living_world.engine import World
from living_world.pressure import gate
from living_world.server import peak_rss_kib


SEED = 9184  # Previously used fixture seed, deliberately not a new science seed.
STEPS = 800
POPULATION = 10
CHECKPOINT = 400


def source_hash(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def make_world():
    return World(
        "lw-adapt-engineering-9184", SEED,
        datetime(2026, 12, 10, 3, tzinfo=timezone.utc),
        mode="research", population=POPULATION, controller="genesis_adapt",
        chunks=2, partition_history=True, crop_seconds=30,
        shelter_seconds=40, regrowth_seconds=3600, hunger_per_second=0.002,
    )


def run():
    pressure = [gate()]
    world = make_world()
    initial_known = {a["id"]: len(a["known"]) for a in world.agents}
    counts = Counter()
    blocked = Counter()
    cursor = len(world.state["events"])
    checkpoint = None
    cpu_start = time.process_time()
    wall_start = time.monotonic()
    for step in range(1, STEPS + 1):
        world.step()
        if world.state["tick"] != step:
            raise RuntimeError(f"world paused at tick {step}: {world.state['paused_reason']}")
        for event in world.state["events"][cursor:]:
            if event["kind"] == "action_completed":
                counts[event["details"]["action"]] += 1
            elif event["kind"] == "action_blocked":
                blocked[event["details"]["action"]] += 1
        cursor = len(world.state["events"])
        if step == CHECKPOINT:
            checkpoint = copy.deepcopy(world.snapshot())
        if step % 50 == 0:
            pressure.append(gate())
            if world.food_balance()["residual"] or world.wood_balance()["residual"]:
                raise AssertionError("resource conservation failed")
    primary_cpu = time.process_time() - cpu_start
    primary_wall = time.monotonic() - wall_start
    primary_digest = world.digest()
    replay = World.restore(checkpoint)
    for step in range(CHECKPOINT + 1, STEPS + 1):
        if step % 50 == 0:
            pressure.append(gate())
        replay.step()
        if replay.state["tick"] != step:
            raise RuntimeError(f"replay paused at tick {step}")
    if replay.digest() != primary_digest:
        raise AssertionError("checkpoint replay diverged")
    pressure.append(gate())
    return {
        "verdict": "ENGINEERING_MEASURED", "seed": SEED,
        "controller": "genesis_adapt", "steps": STEPS,
        "population_initial": POPULATION,
        "population_surviving": sum(a["alive"] for a in world.agents),
        "deaths": Counter(e["details"].get("cause") for e in world.state["events"]
                          if e["kind"] == "death"),
        "actions_completed": counts, "actions_blocked": blocked,
        "new_known_tiles": {a["id"]: len(a["known"]) - initial_known[a["id"]]
                            for a in world.agents},
        "shelters": world.shelter_counts(),
        "growing_crops": sum(t["crop"] is not None for t in world.state["tiles"]),
        "food_balance": world.food_balance(), "wood_balance": world.wood_balance(),
        "state_sha256": primary_digest, "checkpoint_replay_equal": True,
        "primary_cpu_seconds": round(primary_cpu, 3),
        "primary_wall_seconds": round(primary_wall, 3),
        "peak_rss_mib": round(peak_rss_kib() / 1024, 3),
        "source_sha256": {p: source_hash(p) for p in
                          ("living_world/engine.py", "living_world/adapt.py")},
        "pressure_readings": pressure,
        "claim_limit": "Authored behavior only; no survival or learning superiority claim.",
    }


if __name__ == "__main__":
    output = Path(sys.argv[1])
    output.parent.mkdir(parents=True, exist_ok=True)
    try:
        result = run()
    except BaseException as exc:
        output.write_text(json.dumps({"verdict": "FAILED", "seed": SEED,
                                      "error": repr(exc)}, indent=2) + "\n")
        raise
    output.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")
    print(json.dumps({k: result[k] for k in
                      ("verdict", "population_surviving", "actions_completed",
                       "shelters", "growing_crops", "checkpoint_replay_equal",
                       "primary_wall_seconds", "peak_rss_mib")}))
