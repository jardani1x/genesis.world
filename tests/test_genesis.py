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

from genesis.engine import World
from genesis.persistence import SnapshotStore


class TestWorld(unittest.TestCase):
    def test_population_and_terrain_safety(self):
        world = World(seed=11, width=64, height=64, initial_grazers=25, initial_hunters=5, population_cap=60)
        for _ in range(80):
            world.step()
        self.assertLessEqual(len(world.creatures), 60)
        self.assertTrue(all(world._is_land(c.x, c.y) for c in world.creatures))
        self.assertGreater(world.tick, 0)
        self.assertEqual(len(world.flora), 4096)

    def test_same_seed_same_history(self):
        a = World(seed=53, width=64, height=64, initial_grazers=16, initial_hunters=4, population_cap=60)
        b = World(seed=53, width=64, height=64, initial_grazers=16, initial_hunters=4, population_cap=60)
        for _ in range(20):
            a.step()
            b.step()
        a_state, b_state = a.serialize(), b.serialize()
        self.assertEqual(a_state, b_state)

    def test_serialization_restore_continues_identically(self):
        original = World(seed=47, width=64, height=64, initial_grazers=35, initial_hunters=4, population_cap=100)
        for _ in range(35):
            original.step()
        restored = World.from_state(original.serialize())
        for _ in range(20):
            original.step()
            restored.step()
        self.assertEqual(original.serialize(), restored.serialize())

    def test_species_can_go_extinct_without_auto_respawn(self):
        world = World(seed=6, width=32, height=32, initial_grazers=0, initial_hunters=3, population_cap=5)
        for _ in range(130):
            world.step()
        self.assertEqual(sum(c.kind == 'grazer' for c in world.creatures), 0)
        self.assertEqual(world.total_births, 0)


class TestPersistence(unittest.TestCase):
    def test_database_recovery(self):
        with tempfile.TemporaryDirectory() as temp:
            store = SnapshotStore(Path(temp) / 'genesis.sqlite3')
            self.assertIsNone(store.load())
            world = World(seed=18, width=64, height=64, initial_grazers=20, initial_hunters=2, population_cap=90)
            for _ in range(10):
                world.step()
            store.save(world.serialize())
            reloaded = World.from_state(store.load())
            self.assertEqual(world.serialize(), reloaded.serialize())
            self.assertEqual(store.status()['saved_tick'], 10)


class TestServer(unittest.TestCase):
    def test_server_health_controls_and_clean_shutdown(self):
        with tempfile.TemporaryDirectory() as tmp:
            with socket.socket() as sock:
                sock.bind(('127.0.0.1', 0))
                port = sock.getsockname()[1]
            env = dict(os.environ,
                GENESIS_DATA_DIR=tmp,
                GENESIS_PORT_INTERNAL=str(port),
                GENESIS_BIND='127.0.0.1',
                GENESIS_ADMIN_TOKEN='test-token-secret',
                GENESIS_INITIAL_GRAZERS='12',
                GENESIS_INITIAL_HUNTERS='2',
                GENESIS_MAX_CREATURES='100',
                GENESIS_TPS='5')
            process = subprocess.Popen([sys.executable, '-m', 'genesis.server'], env=env,
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            try:
                for _ in range(50):
                    try:
                        with urlopen(f'http://127.0.0.1:{port}/api/health', timeout=1) as result:
                            health = json.load(result)
                        break
                    except Exception:
                        time.sleep(0.1)
                else:
                    self.fail('Genesis server did not start')
                self.assertEqual(health['status'], 'ok')
                with urlopen(f'http://127.0.0.1:{port}/api/world') as response:
                    data = json.load(response)
                self.assertEqual(data['width'], 128)
                self.assertEqual(len(data['creatures']), 14)
                url = f'http://127.0.0.1:{port}/api/control'
                body = json.dumps({'action':'pause'}).encode()
                with self.assertRaises(HTTPError) as err:
                    urlopen(Request(url, data=body, method='POST', headers={'Authorization':'Bearer bad'}))
                self.assertEqual(err.exception.code, 403)
                with urlopen(Request(url, data=body, method='POST', headers={'Authorization':'Bearer test-token-secret'})) as result:
                    control = json.load(result)
                self.assertTrue(control['paused'])
            finally:
                process.send_signal(signal.SIGTERM)
                try:
                    stdout, stderr = process.communicate(timeout=6)
                except subprocess.TimeoutExpired:
                    process.kill()
                    stdout, stderr = process.communicate()
                    self.fail('Genesis did not shut down cleanly: '+stderr.decode()[-500:])
            self.assertEqual(process.returncode, 0, stderr.decode()[-500:])
            self.assertIsNotNone(SnapshotStore(Path(tmp) / 'genesis.sqlite3').load())


if __name__ == '__main__':
    unittest.main()
