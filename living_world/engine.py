"""Deterministic, renderer-independent world mechanics.

The reference controller is authored demonstration logic, not learned behaviour.
All rates are per simulated second; each call to step advances exactly 0.5 s.
"""

from __future__ import annotations

import copy
from collections import deque
import hashlib
import json
import math
import random
from datetime import datetime, timedelta, timezone
from typing import Any

DT = 0.5
FORMAT_VERSION = 1
SGT = timezone(timedelta(hours=8))
ACTION_DURATIONS = {
    "move": 1.0, "inspect": 0.5, "collect_food": 1.0,
    "collect_seed": 1.0, "gather_wood": 2.0, "eat": 1.0,
    "drink": 1.0, "rest": 2.0, "plant": 2.0,
    "harvest": 2.0, "build": 2.0, "repair": 2.0,
}


def iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="milliseconds")


def canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _tuple_tree(value: Any) -> Any:
    return tuple(_tuple_tree(v) for v in value) if isinstance(value, list) else value


class World:
    """Up to four bounded chunks and 1–50 authored organisms; no legacy world access."""

    ACTION_DURATIONS = ACTION_DURATIONS

    def __init__(
        self,
        world_id: str,
        seed: int,
        started_at: datetime,
        *,
        mode: str = "research",
        crop_seconds: float = 3600.0,
        width: int = 16,
        height: int = 16,
        history_limit: int = 100_000,
        population: int = 1,
        controller: str = "authored_reference",
        regrowth_seconds: float | None = None,
        hunger_per_second: float = 0.002,
        chunks: int = 1,
        partition_history: bool = False,
        shelter_seconds: float = 86400.0,
    ) -> None:
        if not world_id.startswith("lw-") or mode not in {"live", "research", "replay"}:
            raise ValueError("Living World ID must start lw- and mode must be explicit")
        if started_at.tzinfo is None or crop_seconds <= 0 or min(width, height) < 10 or history_limit < 100:
            raise ValueError("invalid time, growth duration or region size")
        if type(population) is not int or not 1 <= population <= 50 or controller not in {"authored_reference", "authored_forager", "genesis_adapt"}:
            raise ValueError("unsupported population or controller")
        if (regrowth_seconds is not None and regrowth_seconds <= 0) or hunger_per_second < 0:
            raise ValueError("invalid ecology rates")
        if chunks not in {1, 2} or max(width, height) > 16 or (chunks == 2 and (width, height) != (16, 16)):
            raise ValueError("hard chunk cap is a 2x2 set of 16x16 chunks")
        if not math.isfinite(shelter_seconds) or shelter_seconds <= 0:
            raise ValueError("invalid shelter wear duration")
        width, height = width * chunks, height * chunks
        self._active_agent = None
        self.rng = random.Random(seed)
        self.state: dict[str, Any] = {
            "format_version": FORMAT_VERSION,
            "world_id": world_id,
            "mode": mode,
            "seed": seed,
            "tick": 0,
            "simulated_through_utc": iso(started_at),
            "config": {"dt": DT, "crop_seconds": crop_seconds, "width": width, "height": height, "history_limit": history_limit},
            "tiles": [],
            "agent": {},
            "events": [],
            "samples": [],
            "next_event_id": 1,
            "paused_reason": None,
        }
        if chunks == 2:
            self.config.update(chunk_version=1, chunk_size=16, chunks_across=2)
        if partition_history:
            from .history import empty
            self.config["history_version"] = 1
            self.state["archived_history"] = empty()
        cx, cy = min(width, 16) // 2, min(height, 16) // 2
        chunk_rngs = {(x, y): random.Random(f"lw-chunk-v1:{seed}:{x}:{y}")
                      for y in range(chunks) for x in range(chunks)}
        for y in range(height):
            for x in range(width):
                terrain_rng = chunk_rngs[x // 16, y // 16] if chunks == 2 else self.rng
                # Terrain generation consumes the world RNG, whose full state is saved.
                n = terrain_rng.random()
                water = n < 0.07 and (x, y) not in {
                    (cx, cy), (cx + 1, cy), (cx, cy + 1),
                    (cx, cy + 2), (cx, cy + 2), (cx, cy + 3), (cx, cy + 4),
                }
                self.state["tiles"].append({
                    "terrain": "water" if water else "land",
                    "soil": 0.0 if water else round(0.45 + 0.5 * terrain_rng.random(), 4),
                    "moisture": 1.0 if water else round(0.45 + 0.5 * terrain_rng.random(), 4),
                    "wild_food": 0 if water else int(terrain_rng.random() < 0.13),
                    "wild_seeds": 0 if water else int(terrain_rng.random() < 0.15),
                    "wood": 0 if water else int(terrain_rng.random() < 0.12) * 2,
                    "crop": None,
                    "shelter": None,
                })
        # A reproducible local fixture gives the reference controller a viable
        # route without giving the agent a complete map.
        home = self.tile(cx, cy)
        home.update(terrain="land", soil=0.9, moisture=0.9)
        self.tile(cx + 1, cy).update(terrain="land", wild_food=1, wild_seeds=1)
        self.tile(cx, cy + 1).update(terrain="land", wood=2)
        for y in range(cy + 2, cy + 5):
            self.tile(cx, y)["terrain"] = "land"
        self.state["agent"] = {
            "id": "organism-1", "parent_id": None, "lineage": "founder-1",
            "controller_type": "authored_reference", "x": cx, "y": cy,
            "home": [cx, cy], "age_seconds": 0.0, "health": 100.0,
            "energy": 100.0, "hydration": 100.0, "fatigue": 0.0,
            "inventory": {"food": 0, "seed": 0, "wood": 0},
            "capacity": 5, "known": {}, "stage": "forage",
            "pending": None, "alive": True, "last_action": None,
        }
        # Additive format-1 ecology extension; legacy snapshots remain unchanged.
        self.config.update(ecology_version=1, regrowth_seconds=regrowth_seconds,
                           hunger_per_second=hunger_per_second)
        self.state["other_agents"] = []
        self.agent["controller_type"] = controller
        if controller == "genesis_adapt":
            self.agent["adapt_memory"] = {"outcomes": {}}
        for number in range(2, population + 1):
            actor = copy.deepcopy(self.agent)
            actor.update(id=f"organism-{number}", lineage=f"founder-{number}")
            self.state["other_agents"].append(actor)
        for tile in self.state["tiles"]:
            tile["wild_capacity"] = tile["wild_food"]
            tile["regrowth_progress"] = 0.0
        self.state["food_accounting"] = {
            "initial": sum(t["wild_food"] for t in self.state["tiles"]),
            "wild_produced": 0, "crop_produced": 0, "eaten": 0,
        }
        self.config.update(shelter_version=1, shelter_seconds=shelter_seconds)
        self.state["wood_accounting"] = {"initial": sum(t["wood"] for t in self.state["tiles"]), "repair_consumed": 0}
        for actor in self.agents:
            self._active_agent = actor
            self.observe()
        self._active_agent = None
        self.event("world_started", {"controller_type": controller, "population": population})
        self.sample()

    @property
    def agent(self) -> dict[str, Any]:
        return self._active_agent if self._active_agent is not None else self.state["agent"]

    @property
    def agents(self) -> list[dict[str, Any]]:
        return [self.state["agent"], *self.state.get("other_agents", [])]

    def food_balance(self) -> dict[str, Any]:
        account = self.state.get("food_accounting")
        if account is None:
            return {"available": False}
        remaining = sum(t["wild_food"] for t in self.state["tiles"]) + sum(a["inventory"]["food"] for a in self.agents)
        return {**account, "remaining": remaining,
                "residual": account["initial"] + account["wild_produced"] + account["crop_produced"] - account["eaten"] - remaining}

    @staticmethod
    def shelter_status(shelter):
        if shelter is None:
            return "absent"
        if shelter["work"] < 12:
            return "incomplete"
        return "functional" if shelter["condition"] > 0 else "broken"

    def shelter_counts(self):
        return {status: sum(self.shelter_status(t["shelter"]) == status for t in self.state["tiles"])
                for status in ("incomplete", "broken", "functional")}

    def wood_balance(self):
        account = self.state.get("wood_accounting")
        if account is None:
            return {"available": False}
        loose = sum(t["wood"] for t in self.state["tiles"])
        carried = sum(a["inventory"]["wood"] for a in self.agents)
        embodied = sum(t["shelter"]["wood_embodied"] for t in self.state["tiles"] if t["shelter"])
        return {**account, "loose": loose, "carried": carried, "embodied": embodied,
                "residual": account["initial"] - loose - carried - embodied - account["repair_consumed"]}

    @property
    def config(self) -> dict[str, Any]:
        return self.state["config"]

    def tile(self, x: int, y: int) -> dict[str, Any]:
        if not (0 <= x < self.config["width"] and 0 <= y < self.config["height"]):
            raise IndexError("outside bounded region")
        return self.state["tiles"][y * self.config["width"] + x]

    def light(self) -> float:
        local = datetime.fromisoformat(self.state["simulated_through_utc"]).astimezone(SGT)
        hour = local.hour + local.minute / 60 + local.second / 3600
        return 1.0 if 6 <= hour < 18 else 0.15

    def observe(self) -> None:
        a = self.agent
        for y in range(max(0, a["y"] - 2), min(self.config["height"], a["y"] + 3)):
            for x in range(max(0, a["x"] - 2), min(self.config["width"], a["x"] + 3)):
                if abs(x - a["x"]) + abs(y - a["y"]) > 2:
                    continue
                t = self.tile(x, y)
                a["known"][f"{x},{y}"] = {
                    "terrain": t["terrain"], "food": t["wild_food"],
                    "seeds": t["wild_seeds"], "wood": t["wood"],
                    "soil": t["soil"], "moisture": t["moisture"],
                    "crop": copy.deepcopy(t["crop"]),
                    "shelter": copy.deepcopy(t["shelter"]),
                    "observed_tick": self.state["tick"],
                }

    def event(self, kind: str, details: dict[str, Any] | None = None) -> None:
        self.state["events"].append({
            "id": self.state["next_event_id"], "tick": self.state["tick"],
            "at_utc": self.state["simulated_through_utc"],
            "agent_id": None if kind in {"wild_regrowth", "world_started"} else self.agent.get("id"), "kind": kind,
            "details": details or {},
        })
        self.state["next_event_id"] += 1

    def sample(self) -> None:
        tiles = self.state["tiles"]
        self.state["samples"].append({
            "tick": self.state["tick"], "at_utc": self.state["simulated_through_utc"],
            "population": sum(a["alive"] for a in self.agents),
            "wild_food": sum(t["wild_food"] for t in tiles),
            "carried_food": sum(a["inventory"]["food"] for a in self.agents),
            "food_balance": self.food_balance(),
            "wood_balance": self.wood_balance(), "shelter_counts": self.shelter_counts(),
            "agents": [{k: a[k] for k in ("id", "alive", "energy", "hydration")} for a in self.agents],
            "growing_crops": sum(t["crop"] is not None for t in tiles),
            "shelters": self.shelter_counts()["functional"],
            "energy": self.agent["energy"], "hydration": self.agent["hydration"],
        })

    def _capacity_left(self) -> int:
        a = self.agent
        return a["capacity"] - sum(a["inventory"].values())

    def begin(self, action: str, *, target: list[int] | None = None, validate_only: bool = False) -> bool:
        """Validate and start an action; its effect occurs only at completion."""
        a = self.agent
        if not a["alive"] or a["pending"] is not None:
            return False
        t = self.tile(a["x"], a["y"])
        durations = self.ACTION_DURATIONS
        if action not in durations:
            raise ValueError(f"unsupported action {action}")
        if action == "move":
            if target is None or len(target) != 2 or abs(target[0] - a["x"]) + abs(target[1] - a["y"]) != 1:
                return False
            if not (0 <= target[0] < self.config["width"] and 0 <= target[1] < self.config["height"]):
                return False
            if self.tile(*target)["terrain"] != "land":
                return False
        elif action == "collect_food" and (t["wild_food"] < 1 or self._capacity_left() < 1):
            return False
        elif action == "collect_seed" and (t["wild_seeds"] < 1 or self._capacity_left() < 1):
            return False
        elif action == "gather_wood" and (t["wood"] < 1 or self._capacity_left() < 1):
            return False
        elif action == "eat" and a["inventory"]["food"] < 1:
            return False
        elif action == "drink" and not any(
            0 <= a["x"] + dx < self.config["width"]
            and 0 <= a["y"] + dy < self.config["height"]
            and self.tile(a["x"] + dx, a["y"] + dy)["terrain"] == "water"
            for dx, dy in ((0, 0), (1, 0), (-1, 0), (0, 1), (0, -1))
        ):
            return False
        elif action == "plant" and (a["inventory"]["seed"] < 1 or t["crop"] is not None or t["soil"] < 0.5 or t["moisture"] < 0.4):
            return False
        elif action == "harvest" and (t["crop"] is None or t["crop"]["growth"] < 1.0 or self._capacity_left() < 2):
            return False
        elif action == "build" and (t["shelter"] is None and a["inventory"]["wood"] < 2):
            return False
        elif action == "build" and t["shelter"] is not None and t["shelter"]["work"] >= 12:
            return False
        elif action == "repair" and ("shelter_version" not in self.config or t["shelter"] is None
                or t["shelter"]["work"] < 12 or t["shelter"]["condition"] >= 1
                or a["inventory"]["wood"] < 1):
            return False
        if validate_only:
            return True
        a["pending"] = {"action": action, "remaining": durations[action], "target": target}
        self.event("action_started", {"action": action, "duration_seconds": durations[action], "target": target})
        return True

    def _finish(self, pending: dict[str, Any]) -> None:
        a = self.agent
        action = pending["action"]
        # Actions reserve time, not stock. Revalidate against prior actors'
        # completed effects in this same tick to prevent double spending.
        if not self.begin(action, target=pending["target"], validate_only=True):
            self.event("action_blocked", {"action": action, "phase": "completion", "stage": a["stage"]})
            self._adapt_feedback(action, False)
            self.observe()
            return
        t = self.tile(a["x"], a["y"])
        inventory = a["inventory"]
        effects: dict[str, Any] = {}
        if action == "move":
            a["x"], a["y"] = pending["target"]
            effects["position"] = [a["x"], a["y"]]
        elif action == "collect_food":
            t["wild_food"] -= 1
            inventory["food"] += 1
        elif action == "collect_seed":
            t["wild_seeds"] -= 1
            inventory["seed"] += 1
        elif action == "gather_wood":
            t["wood"] -= 1
            inventory["wood"] += 1
        elif action == "eat":
            inventory["food"] -= 1
            if "food_accounting" in self.state:
                self.state["food_accounting"]["eaten"] += 1
            a["energy"] = min(100.0, a["energy"] + 18.0)
        elif action == "drink":
            a["hydration"] = min(100.0, a["hydration"] + 25.0)
        elif action == "rest":
            shelter = t["shelter"]
            benefit = 12.0 if self.shelter_status(shelter) == "functional" else 6.0
            recovered = min(a["fatigue"], benefit)
            a["fatigue"] -= recovered
            effects["fatigue_recovered"] = recovered
            effects["shelter_status"] = self.shelter_status(shelter)
        elif action == "plant":
            inventory["seed"] -= 1
            t["crop"] = {"growth": 0.0, "planted_tick": self.state["tick"]}
        elif action == "harvest":
            t["crop"] = None
            inventory["food"] += 1
            inventory["seed"] += 1
            effects["yield"] = {"food": 1, "seed": 1}
            if "food_accounting" in self.state:
                self.state["food_accounting"]["crop_produced"] += 1
        elif action == "build":
            if t["shelter"] is None:
                inventory["wood"] -= 2
                t["shelter"] = {"work": 0.0, "wood_embodied": 2, "condition": 1.0}
            t["shelter"]["work"] = min(12.0, t["shelter"]["work"] + 2.0)
            effects["work_seconds"] = t["shelter"]["work"]
        elif action == "repair":
            inventory["wood"] -= 1
            self.state["wood_accounting"]["repair_consumed"] += 1
            before = t["shelter"]["condition"]
            t["shelter"]["condition"] = min(1.0, before + 0.5)
            effects.update(wood_consumed=1, condition_before=before, condition_after=t["shelter"]["condition"])
        elif action == "inspect":
            self.observe()
        if action not in {"rest", "inspect"}:
            a["energy"] = max(0.0, a["energy"] - 0.08)
            effects["action_energy_cost"] = 0.08
        else:
            effects["action_energy_cost"] = 0.0
        a["last_action"] = action
        self.observe()
        self.event("action_completed", {"action": action, **effects})
        self._adapt_feedback(action, True)
        self._stage_after(action)

    def _adapt_feedback(self, action: str, success: bool) -> None:
        if self.agent["controller_type"] != "genesis_adapt":
            return
        outcomes = self.agent["adapt_memory"]["outcomes"]
        row = outcomes.setdefault(action, {"score": 0.0, "attempts": 0})
        row["score"] = round(0.75 * row["score"] + 0.25 * (1 if success else -1), 6)
        row["attempts"] = min(16, row["attempts"] + 1)

    def _stage_after(self, action: str) -> None:
        a = self.agent
        if a["controller_type"] in {"authored_forager", "genesis_adapt"}:
            return
        stage = a["stage"]
        if (stage, action) == ("forage", "collect_food"):
            a["stage"] = "eat"
        elif (stage, action) == ("eat", "eat"):
            a["stage"] = "seed"
        elif (stage, action) == ("seed", "collect_seed"):
            a["stage"] = "plant"
        elif (stage, action) == ("plant", "plant"):
            a["stage"] = "harvest"
        elif (stage, action) == ("harvest", "harvest"):
            a["stage"] = "wood"
        elif stage == "wood" and a["inventory"]["wood"] >= 2:
            a["stage"] = "build"
        elif stage == "build" and self.tile(*a["home"])["shelter"] and self.tile(*a["home"])["shelter"]["work"] >= 12:
            a["stage"] = "explore"
        elif stage == "explore" and abs(a["x"] - a["home"][0]) + abs(a["y"] - a["home"][1]) >= 4:
            a["stage"] = "complete"
            self.event("reference_slice_complete", {"known_tiles": len(a["known"])})

    def _reference_decision(self) -> tuple[str, list[int] | None]:
        """Authored demonstration: goals are explicit, never called emergence."""
        a = self.agent
        x, y = a["x"], a["y"]
        hx, hy = a["home"]
        stage = a["stage"]
        if stage in {"forage", "eat", "seed"}:
            destination = [hx + 1, hy]
        elif stage in {"plant", "harvest", "build"}:
            destination = [hx, hy]
        elif stage == "wood":
            destination = [hx, hy + 1]
        elif stage == "explore":
            destination = [hx, hy + 4]
        else:
            return "rest", None
        if [x, y] != destination:
            target = [x + (1 if destination[0] > x else -1 if destination[0] < x else 0), y]
            if target[0] == x:
                target = [x, y + (1 if destination[1] > y else -1)]
            # Only move into locally observed territory.
            if f"{target[0]},{target[1]}" not in a["known"]:
                return "inspect", None
            return "move", target
        if stage == "harvest":
            crop = self.tile(x, y)["crop"]
            return ("harvest" if crop and crop["growth"] >= 1 else "rest"), None
        return {
            "forage": "collect_food", "eat": "eat", "seed": "collect_seed",
            "plant": "plant", "wood": "gather_wood", "build": "build",
            "explore": "inspect",
        }.get(stage, "rest"), None

    def _known_route(self, goal):
        """Search in original BFS order, sharing traversal only within a decision."""
        search = getattr(self, "_decision_routes", None)
        if search is None:
            routes = self._iter_known_routes()
        else:
            visited, pending = search
            for position, first, known in visited:
                if goal(position, known):
                    return position, first
            routes = pending
        for position, first, known in routes:
            if search is not None:
                visited.append((position, first, known))
            if goal(position, known):
                return position, first
        return None

    def _iter_known_routes(self):
        """Lazy remembered-land BFS; no state mutation or unobserved lookup."""
        a = self.agent
        current = (a["x"], a["y"])
        queue = deque([(current, None)])
        seen = {current}
        while queue:
            (x, y), first = queue.popleft()
            known = a["known"].get(f"{x},{y}")
            if known is None or known["terrain"] != "land":
                continue
            yield (x, y), first, known
            for dx, dy in ((1, 0), (0, 1), (-1, 0), (0, -1)):
                nxt = (x + dx, y + dy)
                info = a["known"].get(f"{nxt[0]},{nxt[1]}")
                if (0 <= nxt[0] < self.config["width"] and 0 <= nxt[1] < self.config["height"]
                        and nxt not in seen and info and info["terrain"] == "land"):
                    seen.add(nxt)
                    queue.append((nxt, first or nxt))
        return None

    def path_toward(self, target):
        """Return the next known step, or None for unreachable/already there."""
        route = self._known_route(lambda position, info: position == tuple(target))
        return list(route[1]) if route and route[1] else None

    def _forager_decision(self) -> tuple[str, list[int] | None]:
        # Observe before creating the traversal. Nothing in goal selection
        # changes memory, position or inventory; discard before any action.
        if self.agent["inventory"]["food"] and self.agent["energy"] <= 82:
            return "eat", None
        self.observe()
        self._decision_routes = ([], self._iter_known_routes())
        try:
            return self._forager_goals()
        finally:
            self._decision_routes = None

    def _forager_goals(self) -> tuple[str, list[int] | None]:
        """Authored local-memory BFS; no global resource oracle or learning."""
        a = self.agent
        if a["inventory"]["food"] and a["energy"] <= 82:
            return "eat", None
        current = (a["x"], a["y"])
        mature_crop = lambda position, info: (info.get("crop") is not None
            and info["crop"]["growth"] >= 1 and self._capacity_left() >= 2)
        if a["energy"] <= 82 and not a["inventory"]["food"]:
            food = self._known_route(lambda position, info: info["food"] > 0 and self._capacity_left() > 0)
            if food:
                return ("move", list(food[1])) if food[1] else ("collect_food", None)
            crop = self._known_route(mature_crop)
            if crop:
                return ("move", list(crop[1])) if crop[1] else ("harvest", None)
        if "shelter_version" in self.config:
            damaged = lambda position, info: (info.get("shelter") is not None
                and info["shelter"]["work"] >= 12 and info["shelter"]["condition"] <= 0.5)
            repair = self._known_route(damaged)
            if repair:
                if a["inventory"]["wood"]:
                    return ("move", list(repair[1])) if repair[1] else ("repair", None)
                wood = self._known_route(lambda position, info: info["wood"] > 0 and self._capacity_left() > 0)
                if wood:
                    return ("move", list(wood[1])) if wood[1] else ("gather_wood", None)
            # Shared home is a remembered local site, not a global structure
            # lookup. Completion still revalidates finite material and work.
            home = tuple(a["home"])
            home_info = a["known"].get(f"{home[0]},{home[1]}")
            if home_info and self.shelter_status(home_info.get("shelter")) == "incomplete":
                route = self._known_route(lambda position, info: position == home)
                if route:
                    return ("move", list(route[1])) if route[1] else ("build", None)
            if home_info and home_info.get("shelter") is None:
                if a["inventory"]["wood"] >= 2:
                    route = self._known_route(lambda position, info: position == home)
                    if route:
                        return ("move", list(route[1])) if route[1] else ("build", None)
                elif self._capacity_left() > 0:
                    wood = self._known_route(lambda position, info: info["wood"] > 0)
                    if wood:
                        return ("move", list(wood[1])) if wood[1] else ("gather_wood", None)
            if a["fatigue"] >= 20:
                shelter = self._known_route(lambda position, info: self.shelter_status(info.get("shelter")) == "functional")
                if shelter:
                    return ("move", list(shelter[1])) if shelter[1] else ("rest", None)
                return "rest", None
        crop = self._known_route(mature_crop)
        if crop:
            return ("move", list(crop[1])) if crop[1] else ("harvest", None)
        home = tuple(a["home"])
        home_info = a["known"].get(f"{home[0]},{home[1]}")
        if home_info and home_info.get("crop") is None and a["inventory"]["seed"]:
            if home_info.get("soil", 0) >= .5 and home_info.get("moisture", 0) >= .4:
                route = self._known_route(lambda position, info: position == home)
                if route:
                    return ("move", list(route[1])) if route[1] else ("plant", None)
        route = self._known_route(lambda position, info: info["food"] > 0
                                  and a["inventory"]["food"] == 0 and self._capacity_left() > 0)
        if route:
            return ("move", list(route[1])) if route[1] else ("collect_food", None)
        if home_info and home_info.get("crop") is None and not a["inventory"]["seed"]:
            seed = self._known_route(lambda position, info: info["seeds"] > 0 and self._capacity_left() > 0)
            if seed:
                return ("move", list(seed[1])) if seed[1] else ("collect_seed", None)
        # No known food: expand toward the oldest observed local position.
        choices = []
        for dx, dy in ((1, 0), (0, 1), (-1, 0), (0, -1)):
            nxt = (current[0] + dx, current[1] + dy)
            info = a["known"].get(f"{nxt[0]},{nxt[1]}")
            if info and info["terrain"] == "land":
                choices.append((info["observed_tick"], nxt))
        if choices:
            # Per-agent deterministic offset avoids a shared hidden planner.
            choices.sort()
            nxt = choices[(self.state["tick"] // 4 + int(a["id"].split("-")[-1])) % len(choices)][1]
            return "move", list(nxt)
        return "rest", None

    def _step_agent(self) -> None:
        s, a = self.state, self.agent
        if not a["alive"]:
            return
        a["age_seconds"] += DT
        a["energy"] = max(0.0, a["energy"] - self.config.get("hunger_per_second", 0.002) * DT)
        a["hydration"] = max(0.0, a["hydration"] - 0.003 * DT)
        a["fatigue"] = min(100.0, a["fatigue"] + 0.004 * DT)
        if a["energy"] <= 0 or a["hydration"] <= 0:
            a["alive"] = False
            a["pending"] = None
            self.event("death", {"cause": "energy_exhaustion" if a["energy"] <= 0 else "dehydration"})
            return
        if a["pending"] is None:
            if a["controller_type"] == "genesis_adapt":
                from .adapt import choose
                action, target = choose(self)
            else:
                action, target = self._forager_decision() if a["controller_type"] == "authored_forager" else self._reference_decision()
            if not self.begin(action, target=target):
                self.event("action_blocked", {"action": action, "stage": a["stage"], "phase": "start"})
                self._adapt_feedback(action, False)
                self.observe()
                return
        a["pending"]["remaining"] = round(a["pending"]["remaining"] - DT, 6)
        if a["pending"]["remaining"] <= 0:
            pending = a["pending"]
            a["pending"] = None
            self._finish(pending)

    def step(self) -> None:
        s = self.state
        # Reserve an upper bound including per-patch regrowth and actor events.
        reserve = sum(t.get("wild_capacity", 0) > 0 for t in s["tiles"]) + 4 * len(self.agents)
        if s["paused_reason"]:
            return
        if len(s["events"]) >= self.config["history_limit"] - reserve or len(s["samples"]) >= self.config["history_limit"]:
            s["paused_reason"] = "history_limit_reached"
            return
        s["tick"] += 1
        s["simulated_through_utc"] = iso(datetime.fromisoformat(s["simulated_through_utc"]) + timedelta(seconds=DT))
        light = self.light()
        for index, tile in enumerate(s["tiles"]):
            shelter = tile["shelter"]
            if "shelter_version" in self.config and shelter is not None:
                # Incomplete structures weather too; wear destroys utility, not wood.
                shelter["condition"] = max(0.0, round(shelter["condition"] - DT / self.config["shelter_seconds"], 12))
            crop = tile["crop"]
            suitable = tile["moisture"] >= 0.4 and tile["soil"] >= 0.5
            if crop is not None and suitable:
                crop["growth"] = min(1.0, crop["growth"] + DT * light / self.config["crop_seconds"])
            duration = self.config.get("regrowth_seconds")
            if duration and tile.get("wild_capacity", 0) > tile["wild_food"] and suitable and light == 1.0:
                tile["regrowth_progress"] += DT
                if tile["regrowth_progress"] >= duration:
                    tile["wild_food"] += 1
                    tile["regrowth_progress"] = 0.0
                    s["food_accounting"]["wild_produced"] += 1
                    self.event("wild_regrowth", {"tile_index": index, "food": 1, "source": "environmental_primary_production"})
            elif tile.get("wild_capacity", 0) <= tile["wild_food"]:
                tile["regrowth_progress"] = 0.0
        # Rotate first actor each tick: deterministic serial conflict resolution.
        actors = self.agents
        offset = s["tick"] % len(actors)
        try:
            for actor in actors[offset:] + actors[:offset]:
                self._active_agent = actor
                self._step_agent()
        finally:
            self._active_agent = None
        if s["tick"] % 20 == 0:
            self.sample()

    def snapshot(self) -> dict[str, Any]:
        return {**self.state, "rng_state": self.rng.getstate()}

    def digest(self) -> str:
        snapshot = self.snapshot()
        if "archived_history" in snapshot:
            from .history import extend
            snapshot = dict(snapshot)
            snapshot["archived_history"] = {kind: extend(summary, snapshot[kind])
                                             for kind, summary in snapshot["archived_history"].items()}
            snapshot["events"], snapshot["samples"] = [], []
        return hashlib.sha256(canonical(snapshot)).hexdigest()

    @classmethod
    def restore(cls, snapshot: dict[str, Any]) -> World:
        if snapshot["format_version"] != FORMAT_VERSION:
            raise ValueError("unsupported Living World data format")
        if not {"rng_state", "samples", "paused_reason", "events", "tiles", "agent", "config", "simulated_through_utc"} <= snapshot.keys():
            raise ValueError("incomplete Living World format 1 checkpoint")
        if not {"dt", "crop_seconds", "width", "height", "history_limit"} <= snapshot["config"].keys():
            raise ValueError("incomplete Living World format 1 config")
        if "ecology_version" in snapshot["config"]:
            if snapshot["config"]["ecology_version"] != 1 or not {"other_agents", "food_accounting"} <= snapshot.keys():
                raise ValueError("incomplete or unsupported Living World ecology extension")
            if not {"regrowth_seconds", "hunger_per_second"} <= snapshot["config"].keys() or any(
                not {"wild_capacity", "regrowth_progress"} <= tile.keys() for tile in snapshot["tiles"]
            ):
                raise ValueError("incomplete Living World ecology extension")
        actors = [snapshot["agent"], *snapshot.get("other_agents", [])]
        if not 1 <= len(actors) <= 50 or len({a["id"] for a in actors}) != len(actors):
            raise ValueError("invalid actor count or duplicate identity")
        for actor in actors:
            if actor.get("controller_type") != "genesis_adapt":
                continue
            memory = actor.get("adapt_memory")
            if not isinstance(memory, dict) or set(memory) != {"outcomes"} or not isinstance(memory["outcomes"], dict):
                raise ValueError("invalid GENESIS-ADAPT outcome memory")
            if len(memory["outcomes"]) > len(ACTION_DURATIONS):
                raise ValueError("invalid GENESIS-ADAPT outcome memory")
            for action, row in memory["outcomes"].items():
                if (action not in ACTION_DURATIONS or not isinstance(row, dict)
                        or set(row) != {"score", "attempts"}
                        or type(row["attempts"]) is not int or not 0 <= row["attempts"] <= 16
                        or type(row["score"]) not in {int, float}
                        or not math.isfinite(row["score"]) or not -1 <= row["score"] <= 1):
                    raise ValueError("invalid GENESIS-ADAPT outcome memory")
        config = snapshot["config"]
        if "chunk_version" in config and (config["chunk_version"] != 1 or config.get("chunk_size") != 16
                or config.get("chunks_across") != 2 or (config["width"], config["height"]) != (32, 32)):
            raise ValueError("invalid bounded chunk extension")
        if len(snapshot["tiles"]) != config["width"] * config["height"]:
            raise ValueError("invalid terrain dimensions")
        if ("history_version" in config) != ("archived_history" in snapshot):
            raise ValueError("incomplete history extension")
        if "history_version" in config:
            from .history import empty
            archive = snapshot.get("archived_history", {})
            if config["history_version"] != 1 or set(archive) != set(empty()):
                raise ValueError("incomplete history extension")
            for summary in archive.values():
                if set(summary) != {"count", "sha256"} or not isinstance(summary["count"], int) or summary["count"] < 0:
                    raise ValueError("invalid history commitment")
                if len(summary["sha256"]) != 64:
                    raise ValueError("invalid history commitment")
                bytes.fromhex(summary["sha256"])
        if ("shelter_version" in config) != ("wood_accounting" in snapshot):
            raise ValueError("incomplete shelter extension")
        if "shelter_version" in config:
            duration = config.get("shelter_seconds", 0)
            if config["shelter_version"] != 1 or not math.isfinite(duration) or duration <= 0:
                raise ValueError("invalid shelter extension")
            if set(snapshot["wood_accounting"]) != {"initial", "repair_consumed"} or any(
                    type(v) is not int or v < 0 for v in snapshot["wood_accounting"].values()):
                raise ValueError("invalid wood accounting")
            for tile in snapshot["tiles"]:
                shelter = tile["shelter"]
                if shelter is not None and (not {"work", "condition", "wood_embodied"} <= shelter.keys()
                        or not 0 <= shelter["work"] <= 12 or not 0 <= shelter["condition"] <= 1
                        or shelter["wood_embodied"] != 2):
                    raise ValueError("invalid shelter state")
        world = cls.__new__(cls)
        world.state = {k: v for k, v in snapshot.items() if k != "rng_state"}
        world._active_agent = None
        world.rng = random.Random()
        world.rng.setstate(_tuple_tree(snapshot["rng_state"]))
        return world
