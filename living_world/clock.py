"""Live two-Hz monotonic scheduler and bounded outage gate."""

from __future__ import annotations

import time
from datetime import datetime, timezone

from .engine import DT, World

MAX_CATCHUP_SECONDS = 300.0
MAX_CATCHUP_STEPS = 600
MAX_BATCH = 20
MAX_REPLAY_STEPS_PER_SECOND = 20
CLOCK_JUMP_SECONDS = 2.0


def recovery_status(world: World, now_utc: datetime) -> dict:
    lag = (now_utc.astimezone(timezone.utc) - datetime.fromisoformat(world.state["simulated_through_utc"])).total_seconds()
    if lag < -CLOCK_JUMP_SECONDS:
        return {"state": "clock_regression", "lag_seconds": lag, "steps_allowed": 0}
    if lag > MAX_CATCHUP_SECONDS:
        return {"state": "recovery_decision_required", "lag_seconds": lag, "steps_allowed": 0}
    return {"state": "ready", "lag_seconds": max(0.0, lag), "steps_allowed": min(MAX_CATCHUP_STEPS, int(max(0, lag) / DT))}


class LiveDriver:
    def __init__(self, world: World, *, wall_time=None, monotonic=None):
        if world.state["mode"] != "live":
            raise ValueError("live driver requires live world")
        self.world = world
        self.wall_time = wall_time or (lambda: datetime.now(timezone.utc))
        self.monotonic = monotonic or time.monotonic
        self.last_wall = self.wall_time()
        self.last_mono = self.monotonic()
        self.status = recovery_status(world, self.last_wall)
        self.replay_window_start = self.last_mono
        self.replay_count = 0

    def cycle(self) -> dict:
        wall, mono = self.wall_time(), self.monotonic()
        if self.world.state["paused_reason"]:
            self.status = {"state": self.world.state["paused_reason"], "lag_seconds": recovery_status(self.world, wall)["lag_seconds"], "steps_allowed": 0}
            return self.status
        wall_delta = (wall - self.last_wall).total_seconds()
        mono_delta = mono - self.last_mono
        if wall_delta < -CLOCK_JUMP_SECONDS or abs(wall_delta - mono_delta) > CLOCK_JUMP_SECONDS:
            self.status = {"state": "clock_jump", "lag_seconds": recovery_status(self.world, wall)["lag_seconds"], "steps_allowed": 0}
            return self.status
        self.last_wall, self.last_mono = wall, mono
        if self.status["state"] != "ready":
            return self.status
        current = recovery_status(self.world, wall)
        if current["state"] != "ready":
            self.status = current
            return current
        if mono - self.replay_window_start >= 1.0:
            self.replay_window_start, self.replay_count = mono, 0
        count = min(current["steps_allowed"], MAX_BATCH, MAX_REPLAY_STEPS_PER_SECOND - self.replay_count)
        for _ in range(max(0, count)):
            self.world.step()
        self.replay_count += max(0, count)
        self.status = {**recovery_status(self.world, wall), "steps_replayed": max(0, count)}
        return self.status
