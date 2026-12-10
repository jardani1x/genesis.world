"""Initial GENESIS-ADAPT engineering gates, not ecological fitness tests."""

import copy
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from living_world.adapt import choose
from living_world.engine import World
from living_world.store import WorldStore


def fixture(population=1):
    return World("lw-adapt-test", 9184, datetime(2026, 12, 10, 3, tzinfo=timezone.utc),
                 controller="genesis_adapt", chunks=2, partition_history=True,
                 crop_seconds=8, shelter_seconds=1000, population=population)


class AdaptTests(unittest.TestCase):
    def test_competing_needs_reverse_choice(self):
        world = fixture()
        actor = world.agent
        actor["inventory"]["food"] = 1
        actor["energy"] = 40
        self.assertEqual(choose(world), ("eat", None))
        actor["energy"] = 100
        actor["fatigue"] = 80
        self.assertEqual(choose(world), ("rest", None))
        actor["fatigue"] = 0
        actor["hydration"] = 40
        world.tile(actor["x"], actor["y"] - 1)["terrain"] = "water"
        self.assertEqual(choose(world), ("drink", None))

    def test_feasible_food_seed_crop_shelter_and_exploration_choices(self):
        cases = (
            ("collect_food", lambda w: (w.agent["inventory"].update(food=0),
                                        w.tile(w.agent["x"], w.agent["y"]).update(wild_food=1),
                                        w.agent.update(energy=65))),
            ("harvest", lambda w: (w.agent["inventory"].update(food=1),
                                    w.tile(*w.agent["home"]).update(crop={"growth": 1.0, "planted_tick": 0}),
                                    w.agent.update(energy=100))),
            ("plant", lambda w: (w.agent["inventory"].update(food=1, seed=1),
                                  w.tile(*w.agent["home"]).update(shelter={"work": 12, "condition": 1.0, "wood_embodied": 2}))),
            ("collect_seed", lambda w: (w.agent["inventory"].update(food=1),
                                         w.tile(*w.agent["home"]).update(wild_seeds=1,
                                             shelter={"work": 12, "condition": 1.0, "wood_embodied": 2}))),
            ("gather_wood", lambda w: (w.agent["inventory"].update(food=1),
                                        w.tile(*w.agent["home"]).update(wood=2))),
            ("build", lambda w: w.agent["inventory"].update(food=1, wood=2)),
            ("repair", lambda w: (w.agent["inventory"].update(food=1, wood=1),
                                   w.tile(*w.agent["home"]).update(shelter={"work": 12, "condition": 0.3, "wood_embodied": 2}))),
        )
        for expected, setup in cases:
            with self.subTest(expected=expected):
                world = fixture()
                setup(world)
                self.assertEqual(choose(world), (expected, None))

        world = fixture()
        world.agent["inventory"]["food"] = 1
        world.tile(*world.agent["home"])["shelter"] = {"work": 12, "condition": 1.0, "wood_embodied": 2}
        world.tile(*world.agent["home"])["crop"] = {"growth": 0.0, "planted_tick": 0}
        self.assertEqual(choose(world)[0], "move")

    def test_unseen_remote_food_does_not_change_decision(self):
        control = fixture()
        changed = World.restore(copy.deepcopy(control.snapshot()))
        changed.tile(30, 30)["wild_food"] = 1
        self.assertNotIn("30,30", changed.agent["known"])
        self.assertEqual(choose(control), choose(changed))

    def test_feedback_is_bounded_and_persists_through_save_replay(self):
        world = fixture()
        for _ in range(40):
            world._adapt_feedback("collect_food", False)
        memory = world.agent["adapt_memory"]["outcomes"]["collect_food"]
        self.assertEqual(memory["attempts"], 16)
        self.assertGreaterEqual(memory["score"], -1)
        self.assertLess(memory["score"], 0)
        with tempfile.TemporaryDirectory() as tmp:
            store = WorldStore(Path(tmp) / "world.sqlite3", world.state["world_id"])
            store.initialize(world)
            replay = store.load()
            self.assertEqual(replay.snapshot(), world.snapshot())
            for _ in range(120):
                world.step()
                replay.step()
            self.assertEqual(replay.digest(), world.digest())
            self.assertEqual(world.food_balance()["residual"], 0)
            self.assertEqual(world.wood_balance()["residual"], 0)
        damaged = copy.deepcopy(world.snapshot())
        del damaged["agent"]["adapt_memory"]
        with self.assertRaisesRegex(ValueError, "GENESIS-ADAPT"):
            World.restore(damaged)

    def test_real_contention_blocks_and_records_individual_feedback(self):
        world = fixture(population=2)
        for actor in world.agents:
            world._active_agent = actor
            actor["x"] += 1
            self.assertTrue(world.begin("collect_food"))
        world._active_agent = None
        world.step()
        world.step()
        self.assertEqual(sum(a["inventory"]["food"] for a in world.agents), 1)
        self.assertEqual(sum(e["kind"] == "action_blocked" and
                             e["details"]["phase"] == "completion"
                             for e in world.state["events"]), 1)
        scores = [a["adapt_memory"]["outcomes"]["collect_food"]["score"]
                  for a in world.agents]
        self.assertEqual(sorted(scores), [-0.25, 0.25])
        self.assertEqual(world.food_balance()["residual"], 0)


if __name__ == "__main__":
    unittest.main()
