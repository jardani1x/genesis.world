"""Authored competing-needs controller for disposable Living Worlds.

Only an actor's physiology, inventory and remembered local observations enter
goal selection. Outcome feedback is a small bounded tie preference, not evidence
that this controller improves survival or learns a generally useful policy.
"""

from __future__ import annotations

from collections import deque


def _routes(world):
    actor = world.agent
    known = actor["known"]
    width, height = world.config["width"], world.config["height"]
    start = (actor["x"], actor["y"])
    queue = deque([(start, None, 0)])
    seen = {start}
    while queue:
        position, first, distance = queue.popleft()
        info = known.get(f"{position[0]},{position[1]}")
        if info is None or info["terrain"] != "land":
            continue
        yield position, first, distance, info
        for dx, dy in ((1, 0), (0, 1), (-1, 0), (0, -1)):
            nxt = (position[0] + dx, position[1] + dy)
            remembered = known.get(f"{nxt[0]},{nxt[1]}")
            if (0 <= nxt[0] < width and 0 <= nxt[1] < height and nxt not in seen
                    and remembered is not None and remembered["terrain"] == "land"):
                seen.add(nxt)
                queue.append((nxt, first or nxt, distance + 1))


def choose(world):
    """Return one feasible current action or first step toward a remembered goal."""
    actor = world.agent
    world.observe()
    known = actor["known"]
    inventory = actor["inventory"]
    energy = actor["energy"]
    hydration = actor["hydration"]
    fatigue = actor["fatigue"]
    capacity_left = world._capacity_left()
    home = tuple(actor["home"])
    home_info = known.get(f"{home[0]},{home[1]}")
    home_shelter = world.shelter_status(home_info.get("shelter")) if home_info else "absent"
    damaged_known = any(
        info.get("shelter") and info["shelter"]["work"] >= 12
        and info["shelter"]["condition"] <= 0.5 for info in known.values()
    )
    candidates = []

    def offer(priority, action, first=None, distance=0):
        # The engine remains the authority for actions attempted here. Future
        # cells are checked again when reached and on action completion.
        if first is None and not world.begin(action, validate_only=True):
            return
        duration = world.ACTION_DURATIONS[action]
        feedback = actor["adapt_memory"]["outcomes"].get(action, {}).get("score", 0.0)
        utility = priority / (1 + 0.07 * distance + 0.03 * duration) + 0.3 * feedback
        candidates.append((utility, -distance, action, first))

    if inventory["food"] and energy <= 90:
        offer(10 + (90 - energy) * 0.8, "eat")
    if fatigue >= 25:
        offer(4 + (fatigue - 25) * 0.45, "rest")

    routes = list(_routes(world))
    for position, first, distance, info in routes:
        if (inventory["food"] == 0 or energy < 75) and capacity_left > 0 and info["food"] > 0:
            offer(5 + max(0, 85 - energy) * 0.65, "collect_food", first, distance)
        crop = info.get("crop")
        if crop is not None and crop["growth"] >= 1 and capacity_left >= 2:
            offer(5 + max(0, 85 - energy) * 0.5, "harvest", first, distance)
        if hydration <= 85 and any(
            known.get(f"{position[0] + dx},{position[1] + dy}", {}).get("terrain") == "water"
            for dx, dy in ((0, 0), (1, 0), (-1, 0), (0, 1), (0, -1))
        ):
            offer(8 + (85 - hydration) * 0.8, "drink", first, distance)

        shelter = info.get("shelter")
        if shelter and shelter["work"] >= 12 and shelter["condition"] <= 0.5:
            if inventory["wood"] >= 1:
                offer(5 + (0.5 - shelter["condition"]) * 4 + fatigue / 30, "repair", first, distance)
        if fatigue >= 25 and world.shelter_status(shelter) == "functional":
            offer(5 + (fatigue - 25) * 0.55, "rest", first, distance)

        if position == home and home_info:
            if home_shelter == "incomplete" or (home_shelter == "absent" and inventory["wood"] >= 2):
                offer(4 + fatigue / 35, "build", first, distance)
            if home_info.get("crop") is None and inventory["seed"] >= 1:
                offer(4.2 + max(0, 85 - energy) * 0.08, "plant", first, distance)
        if capacity_left > 0 and info["wood"] > 0:
            if home_shelter == "absent" and inventory["wood"] < 2:
                offer(4 + fatigue / 35, "gather_wood", first, distance)
            elif damaged_known and inventory["wood"] < 1:
                offer(5 + fatigue / 30, "gather_wood", first, distance)
        if (capacity_left > 0 and inventory["seed"] == 0 and home_info
                and home_info.get("crop") is None and info["seeds"] > 0):
            offer(3.8, "collect_seed", first, distance)

        if first is not None and any(
            0 <= position[0] + dx < world.config["width"]
            and 0 <= position[1] + dy < world.config["height"]
            and f"{position[0] + dx},{position[1] + dy}" not in known
            for dx, dy in ((1, 0), (0, 1), (-1, 0), (0, -1))
        ):
            offer(2.5, "inspect", first, distance)

    if not candidates:
        return "rest", None
    _, _, action, first = max(candidates, key=lambda row: (row[0], row[1]))
    return ("move", list(first)) if first is not None else (action, None)
