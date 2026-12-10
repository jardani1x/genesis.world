from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from genesis.engine import ALGORITHMS, World
from genesis.persistence import SnapshotStore


class TestAlgorithmIsolation(unittest.TestCase):
    def test_same_start_distinct_deterministic_policies(self):
        worlds = {
            name: World(seed=791, width=48, height=48, initial_grazers=20,
                        initial_hunters=3, population_cap=60, algorithm=name)
            for name in ALGORITHMS
        }
        baseline = worlds["baseline"]
        for world in worlds.values():
            self.assertEqual(world.terrain, baseline.terrain)
            self.assertEqual([(c.x, c.y) for c in world.creatures],
                             [(c.x, c.y) for c in baseline.creatures])
        self.assertIn("forage_weight", worlds["evolving_policy"].creatures[0].genes)
        self.assertNotIn("forage_weight", baseline.creatures[0].genes)
        for world in worlds.values():
            for _ in range(120):
                world.step()
            restored = World.from_state(world.serialize())
            for _ in range(20):
                world.step()
                restored.step()
            self.assertEqual(world.serialize(), restored.serialize())
        self.assertEqual(len({json.dumps(w.serialize(), sort_keys=True) for w in worlds.values()}), 3)

    def test_legacy_snapshot_defaults_to_baseline(self):
        state = World(seed=7, width=32, height=32).serialize()
        state.pop("algorithm")
        restored = World.from_state(state)
        self.assertEqual(restored.algorithm, "baseline")
        restored.step()
        self.assertEqual(restored.tick, 1)


class TestMultiServer(unittest.TestCase):
    def test_three_worlds_control_isolation_and_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            env = dict(os.environ, GENESIS_DATA_DIR=tmp, GENESIS_SEED="911",
                       GENESIS_BIND="127.0.0.1", GENESIS_PORT_INTERNAL=str(port),
                       GENESIS_ADMIN_TOKEN="test-multi-secret", GENESIS_TPS="5")
            base = f"http://127.0.0.1:{port}"

            def start():
                process = subprocess.Popen([sys.executable, "-m", "genesis.multi_server"],
                                           env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
                for _ in range(80):
                    try:
                        with urlopen(base + "/api/health", timeout=1) as response:
                            if json.load(response)["status"] == "ok":
                                return process
                    except Exception:
                        if process.poll() is not None:
                            break
                        time.sleep(0.1)
                stderr = process.stderr.read().decode()[-1000:] if process.poll() is not None else "startup timeout"
                process.kill()
                process.communicate(timeout=3)
                self.fail(stderr)

            def get(path):
                with urlopen(base + path, timeout=5) as response:
                    return json.load(response)

            def control(world, action, token="test-multi-secret"):
                body = json.dumps({"action": action}).encode()
                request = Request(base + "/api/control?world=" + world, body,
                                  headers={"Authorization": "Bearer " + token,
                                           "Content-Type": "application/json"}, method="POST")
                with urlopen(request, timeout=5) as response:
                    return json.load(response)

            def stop(process):
                process.send_signal(signal.SIGTERM)
                try:
                    _, stderr = process.communicate(timeout=8)
                except subprocess.TimeoutExpired:
                    process.kill()
                    _, stderr = process.communicate(timeout=3)
                    self.fail("Multiworld server did not stop cleanly: " + stderr.decode()[-300:])
                self.assertEqual(process.returncode, 0, stderr.decode()[-600:])

            process = start()
            try:
                ids = [item["id"] for item in get("/api/worlds")["worlds"]]
                self.assertEqual(ids, list(ALGORITHMS))
                for name in ALGORITHMS:
                    world = get("/api/world?world=" + name)
                    self.assertEqual(world["algorithm"], name)
                    self.assertEqual(world["seed"], 911)
                    self.assertGreater(world["stats"]["population"], 0)
                with self.assertRaises(HTTPError) as bad_world:
                    get("/api/world?world=unknown")
                self.assertEqual(bad_world.exception.code, 404)
                with self.assertRaises(HTTPError) as bad_token:
                    control("baseline", "pause", "invalid")
                self.assertEqual(bad_token.exception.code, 403)
                control("energy_aware", "pause")
                paused = get("/api/world?world=energy_aware")["tick"]
                moving = get("/api/world?world=baseline")["tick"]
                time.sleep(0.6)
                self.assertEqual(get("/api/world?world=energy_aware")["tick"], paused)
                self.assertGreater(get("/api/world?world=baseline")["tick"], moving)
                control("energy_aware", "resume")
                before = {name: get("/api/world?world=" + name)["tick"] for name in ALGORITHMS}
            finally:
                stop(process)

            for name in ALGORITHMS:
                store = SnapshotStore(Path(tmp) / name / "genesis.sqlite3")
                self.assertGreaterEqual(store.status()["saved_tick"], before[name])
            process = start()
            try:
                for name in ALGORITHMS:
                    self.assertGreaterEqual(get("/api/world?world=" + name)["tick"], before[name])
            finally:
                stop(process)


if __name__ == "__main__":
    unittest.main()
