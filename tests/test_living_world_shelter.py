"""Finite authored shelter maintenance, negative cases and restart boundaries."""
import copy
import tempfile
import sqlite3
import zlib
from contextlib import closing
import unittest
from datetime import datetime, timezone
from pathlib import Path

from living_world.engine import World, canonical
from living_world.store import WorldStore


def fixture(population=1, duration=20):
    w = World('lw-shelter-test', 9184, datetime(2026, 11, 20, 3, tzinfo=timezone.utc),
              chunks=2, partition_history=True, population=population,
              controller='authored_forager', shelter_seconds=duration)
    return w


def structure(w, work=12, condition=0):
    t = w.tile(w.agent['x'], w.agent['y'])
    t['shelter'] = dict(work=work, condition=condition, wood_embodied=2)
    w.state['wood_accounting']['initial'] += 2  # Explicit fixture endowment.
    return t['shelter']


class ShelterTests(unittest.TestCase):
    def test_elapsed_wear_broken_incomplete_and_rest_control(self):
        for work, condition, expected in ((12, 1, 12), (12, 0, 6), (2, 1, 6)):
            w = fixture(duration=100)
            s = structure(w, work, condition)
            w.agent['fatigue'] = 30
            self.assertTrue(w.begin('rest'))
            for _ in range(4):
                w.step()
            self.assertAlmostEqual(w.agent['fatigue'], 30 + .008 - expected)
            self.assertAlmostEqual(s['condition'], max(0, condition - .02))
            self.assertEqual(w.wood_balance()['residual'], 0)
        w = fixture(duration=1)
        structure(w, condition=1)
        w.step(); w.step()
        self.assertEqual(w.shelter_counts()['broken'], 1)
        self.assertEqual(w.shelter_counts()['functional'], 0)
        w.agent['fatigue'] = 1
        w.agent['pending'] = None
        w.begin('rest')
        for _ in range(4):
            w.step()
        e = [e for e in w.state['events'] if e['kind'] == 'action_completed'][-1]
        self.assertLess(e['details']['fatigue_recovered'], 6)

    def test_repair_finite_cost_limits_and_completion_contention(self):
        w = fixture(50, duration=1e12)
        s = structure(w)
        for a in w.agents:
            a['inventory']['wood'] = 1
            w.state['wood_accounting']['initial'] += 1
            w._active_agent = a
            self.assertTrue(w.begin('repair'))
        w._active_agent = None
        for _ in range(4):
            w.step()
        self.assertEqual(s['condition'], 1)
        self.assertEqual(w.state['wood_accounting']['repair_consumed'], 2)
        self.assertEqual(w.wood_balance()['residual'], 0)
        self.assertEqual(sum(a['inventory']['wood'] for a in w.agents), 48)
        self.assertEqual(sum(e['kind'] == 'action_blocked' for e in w.state['events']), 48)
        w.agent['pending'] = None
        self.assertFalse(w.begin('repair'))
        s['condition'] = 0
        w.agent['inventory']['wood'] = 0
        self.assertFalse(w.begin('repair'))
        w.agent['inventory']['wood'] = 1
        s['work'] = 2
        self.assertFalse(w.begin('repair'))

    def test_local_memory_not_global_structure_oracle(self):
        w = fixture()
        w.agent['fatigue'] = 35
        w.tile(30, 30)['shelter'] = dict(work=12, condition=0, wood_embodied=2)
        self.assertNotIn('30,30', w.agent['known'])
        self.assertEqual(w._forager_decision(), ('move', [8, 9]))  # local wood, not unseen shelter
        structure(w)
        self.assertEqual(w._forager_decision()[0], 'move')  # nearby remembered wood
        w.agent['inventory']['wood'] = 1
        self.assertEqual(w._forager_decision(), ('repair', None))

    def test_maintenance_selection_not_gated_by_fatigue(self):
        w = fixture()
        structure(w)
        w.agent['fatigue'] = 0
        w.agent['inventory']['wood'] = 1
        self.assertEqual(w._forager_decision(), ('repair', None))
        w.agent['inventory']['wood'] = 0
        self.assertEqual(w._forager_decision()[0], 'move')  # remembered wood route

    def test_zero_shelter_home_construction_with_finite_stock(self):
        w = fixture()
        self.assertEqual(w.shelter_counts()['functional'], 0)
        w.agent['inventory']['wood'] = 2
        w.state['wood_accounting']['initial'] += 2  # Explicit test endowment only.
        self.assertEqual(w._forager_decision(), ('build', None))
        self.assertTrue(w.begin('build'))
        for _ in range(4):
            w.step()
        self.assertEqual(w.tile(*w.agent['home'])['shelter']['work'], 2)
        self.assertEqual(w.agent['inventory']['wood'], 0)
        self.assertEqual(w._forager_decision(), ('build', None))
        self.assertEqual(w.wood_balance()['residual'], 0)

    def test_forager_crop_inventory_memory_and_harvest_survive_restore(self):
        w = fixture()
        w.config['crop_seconds'] = 2
        structure(w, condition=1)  # Isolate the food loop from construction.
        def completed(world, action):
            return any(e['kind'] == 'action_completed' and e['details']['action'] == action
                       for e in world.state['events'])
        for _ in range(80):
            w.step()
            if completed(w, 'plant'):
                break
        self.assertTrue(completed(w, 'collect_food'))
        self.assertTrue(completed(w, 'collect_seed'))
        self.assertTrue(completed(w, 'plant'))
        home = tuple(w.agent['home'])
        self.assertIsNotNone(w.tile(*home)['crop'])
        self.assertEqual(w.agent['inventory']['seed'], 0)
        self.assertIsNotNone(w.agent['known'][f'{home[0]},{home[1]}']['crop'])
        with tempfile.TemporaryDirectory(dir='data/living_world-dev') as tmp:
            store = WorldStore(Path(tmp) / 'world.sqlite3', w.state['world_id'])
            store.initialize(w)
            replay = store.load()
            self.assertEqual(w.snapshot(), replay.snapshot())
            for _ in range(120):
                w.step(); replay.step()
                self.assertEqual(w.digest(), replay.digest())
                if completed(w, 'harvest'):
                    break
            self.assertTrue(completed(w, 'harvest'))
            self.assertGreaterEqual(w.agent['inventory']['food'], 1)
            w.agent['energy'] = replay.agent['energy'] = 80
            for _ in range(10):
                w.step(); replay.step()
                self.assertEqual(w.digest(), replay.digest())
                if completed(w, 'eat'):
                    break
            self.assertTrue(completed(w, 'eat'))
            self.assertEqual(w.food_balance()['residual'], 0)
            self.assertEqual(w.wood_balance()['residual'], 0)

    def test_forager_loads_pre_crop_memory_without_new_keys(self):
        w = fixture()
        snapshot = w.snapshot()
        for info in snapshot['agent']['known'].values():
            for key in ('crop', 'soil', 'moisture'):
                info.pop(key, None)
        restored = World.restore(snapshot)
        restored.step()
        home = restored.agent['home']
        self.assertIn('crop', restored.agent['known'][f'{home[0]},{home[1]}'])

    def test_pending_repair_restart_and_extension_rejection(self):
        w = fixture()
        structure(w)
        w.agent['inventory']['wood'] = 1
        w.state['wood_accounting']['initial'] += 1
        w.begin('repair'); w.step()
        with tempfile.TemporaryDirectory(dir='data/living_world-dev') as tmp:
            store = WorldStore(Path(tmp) / 'world.sqlite3', w.state['world_id'])
            store.initialize(w)
            replay = store.load()
            for _ in range(80):
                w.step(); replay.step()
            self.assertEqual(w.digest(), replay.digest())
            self.assertEqual(w.wood_balance()['residual'], 0)
        for field in ('wood_accounting', 'shelter_seconds', 'condition'):
            s = copy.deepcopy(w.snapshot())
            if field == 'wood_accounting':
                del s[field]
            elif field == 'shelter_seconds':
                del s['config'][field]
            else:
                s['tiles'][8*32+8]['shelter'][field] = -1
            with self.assertRaises(ValueError):
                World.restore(s)

    def test_checkpoint_shelter_tamper_rejected(self):
        w = fixture()
        structure(w, condition=1)
        with tempfile.TemporaryDirectory(dir='data/living_world-dev') as tmp:
            store = WorldStore(Path(tmp) / 'world.sqlite3', w.state['world_id'])
            store.initialize(w)
            altered = copy.deepcopy(w.snapshot())
            altered['tiles'][8*32+8]['shelter']['condition'] = 0
            with closing(sqlite3.connect(store.path)) as con, con:
                con.execute('UPDATE checkpoint SET state=?', (zlib.compress(canonical(altered)),))
            with self.assertRaisesRegex(ValueError, 'hash'):
                store.load()

    def test_legacy_extension_absent_remains_loadable(self):
        w = fixture()
        s = copy.deepcopy(w.snapshot())
        for k in ('shelter_version', 'shelter_seconds'):
            del s['config'][k]
        del s['wood_accounting']
        restored = World.restore(s)
        self.assertEqual(restored.wood_balance(), {'available': False})
        restored.step()
