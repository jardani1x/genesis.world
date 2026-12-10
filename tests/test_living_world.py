"""Meaningful gates for the isolated Living World vertical slice."""

import json
import tempfile
import time
import unittest
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Thread

from living_world.clock import LiveDriver, recovery_status
from living_world.backup import export_local, prove_restore
from living_world.engine import World, canonical, iso
from living_world.server import LivingServer
from living_world.store import WorldStore

START = datetime(2026, 11, 16, 3, 0, tzinfo=timezone.utc)  # 11:00 SGT, daylight


def fixture(mode="research"):
    return World("lw-test", 9184, START, mode=mode, crop_seconds=8)


def until(world, condition, max_steps=400):
    for _ in range(max_steps):
        if condition(world):
            return
        world.step()
    raise AssertionError(f"condition not reached; stage={world.agent['stage']}")


class WorldTests(unittest.TestCase):
    def test_reference_slice_resource_accounting_and_incomplete_restore(self):
        original = fixture()
        hx, hy = original.agent["home"]
        source = original.tile(hx + 1, hy)
        initial = {"food": source["wild_food"], "seed": source["wild_seeds"], "wood": original.tile(hx, hy + 1)["wood"]}
        until(original, lambda w: w.agent["stage"] == "harvest" and w.tile(hx, hy)["crop"] is not None)
        self.assertEqual(original.agent["inventory"]["seed"], 0)
        self.assertEqual(source["wild_food"], initial["food"] - 1)
        self.assertEqual(source["wild_seeds"], initial["seed"] - 1)
        self.assertEqual(original.tile(hx, hy)["crop"]["growth"] < 1, True)
        self.assertIn(f"{hx},{hy}", original.agent["known"])
        with tempfile.TemporaryDirectory() as tmp:
            store = WorldStore(Path(tmp) / "world.sqlite3", "lw-test")
            store.initialize(original)
            self.assertEqual(store.integrity(), "ok")
            self.assertEqual(store.load().digest(), original.digest())
            until(original, lambda w: w.agent["stage"] == "build" and w.tile(hx, hy)["shelter"] is not None and w.tile(hx, hy)["shelter"]["work"] < 12)
            self.assertEqual(original.agent["inventory"]["wood"], 0)
            self.assertEqual(original.tile(hx, hy + 1)["wood"], initial["wood"] - 2)
            store.save(original)
            restored = store.load()
            self.assertEqual(restored.digest(), original.digest())
            self.assertEqual(restored.rng.getstate(), original.rng.getstate())
            until(original, lambda w: w.agent["stage"] == "complete")
            until(restored, lambda w: w.agent["stage"] == "complete")
            self.assertEqual(original.digest(), restored.digest())
            self.assertEqual(original.agent["inventory"]["food"], 1)
            self.assertEqual(original.agent["inventory"]["seed"], 1)
            self.assertEqual(original.tile(hx, hy)["shelter"]["wood_embodied"], 2)
            self.assertGreaterEqual(len(original.agent["known"]), 15)
            self.assertEqual(sum(e["kind"] == "reference_slice_complete" for e in original.state["events"]), 1)
            self.assertEqual(sum(e["kind"] == "action_blocked" for e in original.state["events"]), 0)

    def test_shelter_has_measured_rest_benefit(self):
        plain = fixture()
        sheltered = World.restore(json.loads(canonical(plain.snapshot())))
        plain.agent["fatigue"] = sheltered.agent["fatigue"] = 30.0
        hx, hy = plain.agent["home"]
        sheltered.tile(hx, hy)["shelter"] = {"work": 12.0, "wood_embodied": 2, "condition": 1.0}
        for world in (plain, sheltered):
            self.assertTrue(world.begin("rest"))
            for _ in range(4):
                world.step()
        self.assertAlmostEqual(plain.agent["fatigue"] - sheltered.agent["fatigue"], 6.0)

    def test_incomplete_format_fails_closed(self):
        snapshot = json.loads(canonical(fixture().snapshot()))
        del snapshot["samples"]
        with self.assertRaisesRegex(ValueError, "incomplete Living World"):
            World.restore(snapshot)

    def test_single_writer_lease(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "locked.sqlite3"
            first = WorldStore(path, "lw-test")
            second = WorldStore(path, "lw-test")
            first.initialize(fixture())
            with first.writer():
                with self.assertRaisesRegex(RuntimeError, "another writer"):
                    with second.writer():
                        pass

    def test_live_outage_and_clock_jump_do_not_fabricate_steps(self):
        world = fixture("live")
        self.assertEqual(recovery_status(world, START + timedelta(seconds=301))["state"], "recovery_decision_required")
        self.assertEqual(recovery_status(world, START - timedelta(seconds=3))["state"], "clock_regression")
        wall = [START + timedelta(seconds=3)]
        mono = [100.0]
        driver = LiveDriver(world, wall_time=lambda: wall[0], monotonic=lambda: mono[0])
        self.assertEqual(driver.status["steps_allowed"], 6)
        driver.cycle()
        self.assertEqual(world.state["tick"], 6)
        self.assertEqual(world.state["simulated_through_utc"], iso(START + timedelta(seconds=3)))
        before = world.digest()
        wall[0] += timedelta(seconds=10)
        mono[0] += 1
        self.assertEqual(driver.cycle()["state"], "clock_jump")
        self.assertEqual(world.digest(), before)

    def test_renderer_poll_does_not_step(self):
        world = fixture()
        with tempfile.TemporaryDirectory() as tmp:
            store = WorldStore(Path(tmp) / "observer.sqlite3", "lw-test")
            store.initialize(world)
            server = LivingServer("127.0.0.1", 0, store)
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                url = f"http://127.0.0.1:{server.server_address[1]}/api/world"
                before = server.world.digest()
                for _ in range(3):
                    with urllib.request.urlopen(url, timeout=2) as response:
                        payload = json.load(response)
                    self.assertEqual(payload["tick"], 0)
                    self.assertEqual(payload["agent"]["controller_type"], "authored_reference")
                self.assertEqual(server.world.digest(), before)
                self.assertEqual(store.load().digest(), before)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)

    def test_online_export_and_disposable_restore(self):
        world = fixture()
        for _ in range(11):
            world.step()
        with tempfile.TemporaryDirectory() as tmp:
            source = WorldStore(Path(tmp) / "source.sqlite3", "lw-test")
            source.initialize(world)
            backup = Path(tmp) / "backup.sqlite3"
            manifest = export_local(source, backup)
            self.assertEqual(manifest["saved_tick"], 11)
            proof = prove_restore(backup, "lw-test")
            self.assertEqual(proof["verdict"], "PASS")
            self.assertEqual(proof["state_sha256"], world.digest())

    def test_live_world_advances_without_observer_and_saves(self):
        world = World("lw-test", 9184, datetime.now(timezone.utc), mode="live", crop_seconds=3600)
        with tempfile.TemporaryDirectory() as tmp:
            store = WorldStore(Path(tmp) / "live.sqlite3", "lw-test")
            store.initialize(world)
            server = LivingServer("127.0.0.1", 0, store)
            try:
                server.start_simulation()
                time.sleep(1.35)
            finally:
                server.stop_simulation()
                server.server_close()
            self.assertGreaterEqual(server.world.state["tick"], 2)
            self.assertEqual(store.load().digest(), server.world.digest())


if __name__ == "__main__":
    unittest.main()
