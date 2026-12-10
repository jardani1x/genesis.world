"""Genesis: a small, deterministic artificial-life ecosystem.

This is an experiment in inherited variation and selection, not a claim that
intelligence or new biological species will emerge. All life is simulated.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import math
import random
import threading
import time
from typing import Any


GENE_LIMITS: dict[str, tuple[float, float]] = {
    "speed": (0.65, 2.20),
    "vision": (2.0, 11.0),
    "efficiency": (0.55, 1.55),
    "caution": (0.0, 1.0),
    "forage_weight": (0.55, 1.65),
    "distance_weight": (0.35, 1.75),
    "birth_bias": (0.65, 1.35),
}

ALGORITHMS = ("baseline", "energy_aware", "evolving_policy")


def _clamp(value: float, low: float, high: float) -> float:
    return min(high, max(low, value))


def _lerp(a: float, b: float, t: float) -> float:
    return a + (b - a) * t


def _make_lattice(rng: random.Random, width: int, height: int, spacing: int) -> list[list[float]]:
    return [
        [rng.uniform(-1.0, 1.0) for _ in range(width // spacing + 3)]
        for _ in range(height // spacing + 3)
    ]


def _value_noise(grid: list[list[float]], x: int, y: int, scale: int) -> float:
    gx, gy = x // scale, y // scale
    fx, fy = (x % scale) / scale, (y % scale) / scale
    fx, fy = fx * fx * (3 - 2 * fx), fy * fy * (3 - 2 * fy)
    a = _lerp(grid[gy][gx], grid[gy][gx + 1], fx)
    b = _lerp(grid[gy + 1][gx], grid[gy + 1][gx + 1], fx)
    return _lerp(a, b, fy)


@dataclass
class Creature:
    id: int
    kind: str
    x: float
    y: float
    energy: float
    genes: dict[str, float]
    age: int = 0
    generation: int = 0
    parent_id: int | None = None
    born_tick: int = 0
    last_birth_tick: int = 0
    alive: bool = True

    @classmethod
    def from_dict(cls, source: dict[str, Any]) -> "Creature":
        return cls(**source)


class World:
    """Single lock protects the world while the worker and HTTP threads access it."""

    def __init__(
        self,
        seed: int = 2026,
        width: int = 128,
        height: int = 128,
        initial_grazers: int = 160,
        initial_hunters: int = 14,
        population_cap: int = 500,
        algorithm: str = "baseline",
    ) -> None:
        if algorithm not in ALGORITHMS:
            raise ValueError("Unknown life algorithm")
        if not (32 <= width <= 256 and 32 <= height <= 256):
            raise ValueError("Map dimensions must be between 32 and 256")
        if not (1 <= population_cap <= 5000):
            raise ValueError("Population cap must be between 1 and 5000")
        if initial_grazers < 0 or initial_hunters < 0:
            raise ValueError("Starting populations must not be negative")
        if initial_grazers + initial_hunters > population_cap:
            raise ValueError("Starting population exceeds population cap")

        self.lock = threading.RLock()
        self.rng = random.Random(seed)
        self.seed = seed
        self.algorithm = algorithm
        self.width, self.height = width, height
        self.population_cap = population_cap
        self.tick = 0
        self.next_id = 1
        self.total_births = 0
        self.total_deaths = 0
        self.paused = False
        self.last_tick_ms = 0.0
        self.creatures: list[Creature] = []
        self.history: list[dict[str, int]] = []
        self.events: list[dict[str, Any]] = []
        self.terrain: list[int] = []
        self.fertility: list[float] = []
        self.flora: list[float] = []
        self._generate_map()
        for _ in range(initial_grazers):
            self.creatures.append(self._spawn("grazer"))
        for _ in range(initial_hunters):
            self.creatures.append(self._spawn("hunter"))
        self._record_history()
        self._event("Genesis initialized. Two ecological roles enter a new world.", "origin")

    def _generate_map(self) -> None:
        coarse = _make_lattice(self.rng, self.width, self.height, 32)
        medium = _make_lattice(self.rng, self.width, self.height, 16)
        fine = _make_lattice(self.rng, self.width, self.height, 8)
        moisture = _make_lattice(self.rng, self.width, self.height, 24)
        for y in range(self.height):
            for x in range(self.width):
                elevation = (
                    0.60 * _value_noise(coarse, x, y, 32)
                    + 0.29 * _value_noise(medium, x, y, 16)
                    + 0.11 * _value_noise(fine, x, y, 8)
                )
                is_land = elevation > -0.17
                wetness = _value_noise(moisture, x, y, 24)
                fertility = _clamp(0.48 + 0.27 * wetness - 0.10 * elevation, 0.10, 0.90)
                self.terrain.append(1 if is_land else 0)
                self.fertility.append(round(fertility, 3) if is_land else 0.0)
                self.flora.append(self.rng.uniform(20, 80) * fertility if is_land else 0.0)
        if not any(self.terrain):
            raise RuntimeError("Generated world contains no land")

    def _index(self, x: int, y: int) -> int:
        return y * self.width + x

    def _is_land(self, x: float, y: float) -> bool:
        xi, yi = int(x), int(y)
        return 0 <= xi < self.width and 0 <= yi < self.height and bool(self.terrain[self._index(xi, yi)])

    def _land_position(self, near: tuple[float, float] | None = None) -> tuple[float, float]:
        if near:
            for _ in range(24):
                x = _clamp(near[0] + self.rng.uniform(-3, 3), 0, self.width - 0.001)
                y = _clamp(near[1] + self.rng.uniform(-3, 3), 0, self.height - 0.001)
                if self._is_land(x, y):
                    return x, y
        for _ in range(5000):
            x, y = self.rng.uniform(0, self.width - 0.001), self.rng.uniform(0, self.height - 0.001)
            if self._is_land(x, y):
                return x, y
        raise RuntimeError("Unable to find a viable land position")

    def _spawn(self, kind: str, parent: Creature | None = None) -> Creature:
        if kind not in {"grazer", "hunter"}:
            raise ValueError("Unknown ecological role")
        x, y = self._land_position((parent.x, parent.y) if parent else None)
        if parent:
            genes = {
                key: round(_clamp(value + self.rng.gauss(0, 0.075 if key != "vision" else 0.42), *GENE_LIMITS[key]), 4)
                for key, value in parent.genes.items()
            }
            generation = parent.generation + 1
            parent_id = parent.id
        else:
            genes = {
                "speed": round(self.rng.uniform(0.90, 1.35 if kind == "grazer" else 1.95), 4),
                "vision": round(self.rng.uniform(3.0, 6.0 if kind == "grazer" else 9.0), 4),
                "efficiency": round(self.rng.uniform(0.8, 1.2), 4),
                "caution": round(self.rng.uniform(0.3, 0.9), 4),
            }
            if self.algorithm == "evolving_policy":
                # Derived from existing traits; all three modes have identical
                # initial terrain, positions and baseline traits for one seed.
                genes.update({
                    "forage_weight": round(_clamp(1 + 0.6 * (genes["efficiency"] - 1), *GENE_LIMITS["forage_weight"]), 4),
                    "distance_weight": round(_clamp(1 + 0.5 * (genes["speed"] - 1), *GENE_LIMITS["distance_weight"]), 4),
                    "birth_bias": round(_clamp(1 - 0.35 * (genes["efficiency"] - 1), *GENE_LIMITS["birth_bias"]), 4),
                })
            generation, parent_id = 0, None
        creature = Creature(
            id=self.next_id,
            kind=kind,
            x=x,
            y=y,
            energy=round(36 if parent and kind == "grazer" else (67 if parent else self.rng.uniform(42, 68 if kind == "grazer" else 108)), 2),
            genes=genes,
            generation=generation,
            parent_id=parent_id,
            born_tick=self.tick,
            last_birth_tick=self.tick,
        )
        self.next_id += 1
        return creature

    def _event(self, message: str, category: str = "life") -> None:
        self.events.append({"tick": self.tick, "message": message, "category": category})
        if len(self.events) > 70:
            del self.events[:-70]

    def _move(self, creature: Creature, dx: float, dy: float) -> bool:
        distance = math.hypot(dx, dy)
        if distance < 0.001:
            return False
        stride = creature.genes["speed"]
        dx, dy = (dx / distance) * stride, (dy / distance) * stride
        next_x = _clamp(creature.x + dx, 0, self.width - 0.001)
        next_y = _clamp(creature.y + dy, 0, self.height - 0.001)
        if self._is_land(next_x, next_y):
            creature.x, creature.y = next_x, next_y
            return True
        # Trying either axis allows creatures to navigate around shorelines.
        if self._is_land(next_x, creature.y):
            creature.x = next_x
            return True
        if self._is_land(creature.x, next_y):
            creature.y = next_y
            return True
        return False

    def _nearest(self, source: Creature, candidates: list[Creature], radius: float) -> Creature | None:
        best, best_dist = None, radius * radius
        for creature in candidates:
            if not creature.alive:
                continue
            d = (source.x - creature.x) ** 2 + (source.y - creature.y) ** 2
            if d < best_dist:
                best, best_dist = creature, d
        return best

    def _feed_grazer(self, creature: Creature) -> None:
        target = self._index(int(creature.x), int(creature.y))
        eaten = min(self.flora[target], 4.0 + 1.2 * creature.genes["efficiency"])
        self.flora[target] -= eaten
        creature.energy += eaten * (0.82 + 0.18 * creature.genes["efficiency"])

    def _update_grazer(self, creature: Creature, hunters: list[Creature]) -> None:
        threat = self._nearest(creature, hunters, creature.genes["vision"] * (0.6 + creature.genes["caution"]))
        if threat:
            self._move(creature, creature.x - threat.x, creature.y - threat.y)
        elif self.algorithm == "energy_aware":
            self._forage_energy_aware(creature)
        elif self.algorithm == "evolving_policy":
            self._forage_evolving_policy(creature)
        else:
            current_index = self._index(int(creature.x), int(creature.y))
            if self.flora[current_index] < 8:
                radius = min(7, int(creature.genes["vision"]))
                best_score, destination = -1000.0, None
                # Sparse sampling is intentional: creatures have imperfect local senses.
                for _ in range(18):
                    dx, dy = self.rng.randint(-radius, radius), self.rng.randint(-radius, radius)
                    nx, ny = int(creature.x) + dx, int(creature.y) + dy
                    if not self._is_land(nx, ny):
                        continue
                    food = self.flora[self._index(nx, ny)]
                    score = food - 0.8 * math.hypot(dx, dy) + self.rng.uniform(-4, 4)
                    if score > best_score:
                        best_score, destination = score, (dx, dy)
                if destination:
                    self._move(creature, *destination)
            elif self.rng.random() < 0.12:
                self._move(creature, self.rng.uniform(-1, 1), self.rng.uniform(-1, 1))
        self._feed_grazer(creature)
        creature.energy -= 2.55 + creature.genes["speed"] * 0.22 + (1.5 - creature.genes["efficiency"]) * 0.35

    def _forage_energy_aware(self, creature: Creature) -> None:
        """Spend movement only when a nearby patch repays its travel cost."""
        current = self.flora[self._index(int(creature.x), int(creature.y))]
        if current >= 15:
            return
        radius = min(8, int(creature.genes["vision"]) + 1)
        best_score, destination = current + 2, None
        for _ in range(20):
            dx, dy = self.rng.randint(-radius, radius), self.rng.randint(-radius, radius)
            nx, ny = int(creature.x) + dx, int(creature.y) + dy
            if not self._is_land(nx, ny):
                continue
            score = self.flora[self._index(nx, ny)] - 1.4 * math.hypot(dx, dy)
            if score > best_score:
                best_score, destination = score, (dx, dy)
        if destination:
            self._move(creature, *destination)

    def _forage_evolving_policy(self, creature: Creature) -> None:
        """Inherited weights rank food against travel; no lifetime learning."""
        current = self.flora[self._index(int(creature.x), int(creature.y))]
        if current >= 24 and creature.energy >= 75:
            return
        radius = min(8, int(creature.genes["vision"]) + 1)
        food_weight = creature.genes["forage_weight"]
        travel_weight = creature.genes["distance_weight"]
        best_score, destination = current * food_weight, None
        for _ in range(18):
            dx, dy = self.rng.randint(-radius, radius), self.rng.randint(-radius, radius)
            nx, ny = int(creature.x) + dx, int(creature.y) + dy
            if not self._is_land(nx, ny):
                continue
            score = self.flora[self._index(nx, ny)] * food_weight - travel_weight * math.hypot(dx, dy)
            if score > best_score:
                best_score, destination = score, (dx, dy)
        if destination:
            self._move(creature, *destination)

    def _update_hunter(self, creature: Creature, grazers: list[Creature]) -> None:
        target = self._nearest(creature, grazers, creature.genes["vision"])
        if target:
            self._move(creature, target.x - creature.x, target.y - creature.y)
            if (creature.x - target.x) ** 2 + (creature.y - target.y) ** 2 < 1.6:
                if target.alive:
                    target.alive = False
                    creature.energy += 70 * creature.genes["efficiency"]
                    self.total_deaths += 1
        else:
            self._move(creature, self.rng.uniform(-1, 1), self.rng.uniform(-1, 1))
        creature.energy -= 1.35 + creature.genes["speed"] * 0.25 + (1.5 - creature.genes["efficiency"]) * 0.35

    def _reproduce(self, creature: Creature, newborns: list[Creature]) -> None:
        if len(self.creatures) + len(newborns) >= self.population_cap:
            return
        threshold = 105 if creature.kind == "grazer" else 150
        cooldown = 105 if creature.kind == "grazer" else 115
        if self.algorithm == "energy_aware" and creature.kind == "grazer":
            threshold = 128
            cooldown = 125
            if self.flora[self._index(int(creature.x), int(creature.y))] < 12:
                return
        elif self.algorithm == "evolving_policy":
            threshold *= creature.genes["birth_bias"]
        if creature.age < 45 or creature.energy < threshold or self.tick - creature.last_birth_tick < cooldown:
            return
        creature.energy -= 48 if creature.kind == "grazer" else 73
        creature.last_birth_tick = self.tick
        child = self._spawn(creature.kind, creature)
        newborns.append(child)
        self.total_births += 1
        if child.generation >= 1 and (child.generation % 5 == 0 or self.rng.random() < 0.035):
            self._event(f"Generation {child.generation} {creature.kind} born (#{child.id}).", "evolution")

    def _record_history(self) -> None:
        grazers = sum(1 for c in self.creatures if c.kind == "grazer")
        hunters = len(self.creatures) - grazers
        self.history.append({"tick": self.tick, "grazers": grazers, "hunters": hunters})
        if len(self.history) > 360:
            del self.history[:-360]

    def season(self) -> str:
        phases = ("Spring", "Summer", "Autumn", "Winter")
        return phases[(self.tick // 240) % 4]

    def step(self) -> None:
        with self.lock:
            if self.paused:
                return
            start = time.perf_counter()
            self.tick += 1
            season_growth = {"Spring": 1.25, "Summer": 1.0, "Autumn": 0.68, "Winter": 0.16}[self.season()]
            for i, is_land in enumerate(self.terrain):
                if is_land:
                    biomass = self.flora[i]
                    self.flora[i] = min(100.0, biomass + (0.05 + 0.34 * self.fertility[i]) * season_growth * (1 - biomass / 100.0))
            grazers = [c for c in self.creatures if c.kind == "grazer" and c.alive]
            hunters = [c for c in self.creatures if c.kind == "hunter" and c.alive]
            self.rng.shuffle(grazers)
            self.rng.shuffle(hunters)
            newborns: list[Creature] = []
            for creature in grazers:
                creature.age += 1
                self._update_grazer(creature, hunters)
                self._reproduce(creature, newborns)
            for creature in hunters:
                creature.age += 1
                self._update_hunter(creature, grazers)
                self._reproduce(creature, newborns)
            old_counts = {"grazer": len(grazers), "hunter": len(hunters)}
            surviving = []
            for creature in self.creatures:
                if creature.alive and creature.energy > 0 and creature.age < (750 if creature.kind == "grazer" else 850):
                    creature.energy = min(creature.energy, 200.0)
                    surviving.append(creature)
                elif creature.alive:
                    self.total_deaths += 1
            self.creatures = surviving + newborns
            if self.tick % 10 == 0:
                self._record_history()
            if self.tick % 240 == 0:
                self._event(f"{self.season()} has begun.", "environment")
            for kind in ("grazer", "hunter"):
                if old_counts[kind] > 0 and not any(c.kind == kind for c in self.creatures):
                    self._event(f"The last {kind} has died. This ecological role is extinct.", "extinction")
            self.last_tick_ms = round((time.perf_counter() - start) * 1000, 2)

    def serialize(self) -> dict[str, Any]:
        """Full reproducible state. Caller must hold lock when used concurrently."""
        with self.lock:
            version, state, gaussian = self.rng.getstate()
            return {
                "schema": 1,
                "seed": self.seed,
                "algorithm": self.algorithm,
                "width": self.width,
                "height": self.height,
                "population_cap": self.population_cap,
                "tick": self.tick,
                "next_id": self.next_id,
                "total_births": self.total_births,
                "total_deaths": self.total_deaths,
                "terrain": self.terrain,
                "fertility": self.fertility,
                "flora": self.flora,
                "creatures": [asdict(creature) for creature in self.creatures],
                "history": self.history,
                "events": self.events,
                "rng_state": [version, list(state), gaussian],
            }

    @classmethod
    def from_state(cls, state: dict[str, Any]) -> "World":
        if state.get("schema") != 1:
            raise ValueError("Unsupported Genesis snapshot version")
        world = cls.__new__(cls)
        world.lock = threading.RLock()
        world.seed = int(state["seed"])
        world.algorithm = state.get("algorithm", "baseline")
        if world.algorithm not in ALGORITHMS:
            raise ValueError("Unsupported life algorithm in snapshot")
        world.width, world.height = int(state["width"]), int(state["height"])
        world.population_cap = int(state["population_cap"])
        world.tick, world.next_id = int(state["tick"]), int(state["next_id"])
        world.total_births, world.total_deaths = int(state["total_births"]), int(state["total_deaths"])
        world.terrain = [int(x) for x in state["terrain"]]
        world.fertility = [float(x) for x in state["fertility"]]
        world.flora = [float(x) for x in state["flora"]]
        world.creatures = [Creature.from_dict(source) for source in state["creatures"]]
        if world.algorithm == "evolving_policy" and any(
            not {"forage_weight", "distance_weight", "birth_bias"}.issubset(creature.genes)
            for creature in world.creatures
        ):
            raise ValueError("Evolving-policy snapshot has incomplete policy genes")
        world.history = state["history"]
        world.events = state["events"]
        world.last_tick_ms = 0.0
        world.paused = False
        world.rng = random.Random()
        version, raw_state, gaussian = state["rng_state"]
        world.rng.setstate((version, tuple(raw_state), gaussian))
        if len(world.terrain) != world.width * world.height or len(world.flora) != len(world.terrain):
            raise ValueError("Corrupted world snapshot dimensions")
        return world

    def public_state(self, ticks_per_second: float) -> dict[str, Any]:
        with self.lock:
            grazers = [c for c in self.creatures if c.kind == "grazer"]
            hunters = [c for c in self.creatures if c.kind == "hunter"]
            return {
                "tick": self.tick,
                "seed": self.seed,
                "algorithm": self.algorithm,
                "season": self.season(),
                "paused": self.paused,
                "tps": ticks_per_second,
                "last_tick_ms": self.last_tick_ms,
                "width": self.width,
                "height": self.height,
                "terrain": self.terrain,
                "flora": [round(v) for v in self.flora],
                "creatures": [
                    {
                        "id": c.id,
                        "kind": c.kind,
                        "x": round(c.x, 3),
                        "y": round(c.y, 3),
                        "energy": round(c.energy, 1),
                        "age": c.age,
                        "generation": c.generation,
                        "parent_id": c.parent_id,
                        "genes": c.genes,
                    }
                    for c in self.creatures
                ],
                "stats": {
                    "population": len(self.creatures),
                    "grazers": len(grazers),
                    "hunters": len(hunters),
                    "generations": max((c.generation for c in self.creatures), default=0),
                    "total_births": self.total_births,
                    "total_deaths": self.total_deaths,
                    "plant_cover": round(sum(1 for i, v in enumerate(self.flora) if self.terrain[i] and v > 15) / max(1, sum(self.terrain)) * 100, 1),
                    "avg_speed_grazer": round(sum(c.genes["speed"] for c in grazers) / len(grazers), 3) if grazers else None,
                    "avg_speed_hunter": round(sum(c.genes["speed"] for c in hunters) / len(hunters), 3) if hunters else None,
                },
                "history": self.history,
                "events": list(reversed(self.events[-16:])),
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
