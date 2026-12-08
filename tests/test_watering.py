import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from tidalridge import roots
from tidalridge.input import InputError

ROOT = Path(__file__).resolve().parents[1]

# gamma-normal 建场数据，A 岸根区改为 2 L 水、2 g 盐，其余照旧。
SEGMENT_A = dict(lower_f=0, lower_c=0, upper_f=4, upper_c=0, target=10, cliff_gap=4,
                 dune=0, fence=0, fence_capacity=0, water=2, salt=2, water_capacity=6, cover=2)
SEGMENT_B = dict(lower_f=0, lower_c=0, upper_f=0, upper_c=0, target=10, cliff_gap=4,
                 dune=0, fence=0, fence_capacity=0, water=4, salt=0, water_capacity=6, cover=0)


def load(scene, bucket, a=None, b=None):
    return dict(command='load', input=dict(
        scene=scene, event='start', rules=1, mode='joint', expected_revision=0,
        bucket=bucket, segments={'A': dict(a or SEGMENT_A), 'B': dict(b or SEGMENT_B)}))


def order(litres_min, litres_max, window='any', min_water=0, max_salt=1000, evaporation=0):
    return dict(litres_min=litres_min, litres_max=litres_max, window=window,
                min_water=min_water, max_salt=max_salt, evaporation=evaporation)


def step(scene, event, tick, wave, speed, watering_a, watering_b, prefer=None):
    data = dict(scene=scene, event=event, tick=tick, expected_revision=tick,
                wave=wave, batches=[], speed=speed, direction='AB',
                clear={'A': False, 'B': False},
                watering={'A': watering_a, 'B': watering_b})
    if prefer is not None:
        data['prefer'] = prefer
    return dict(command='step', input=data)


def amounts(receipt, kind, segment=None):
    return [e['amount'] for e in receipt['entries'] if e['kind'] == kind and
            (segment is None or e['segment'] == segment)]


class Watering(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.db = Path(self.directory.name) / 'coast.sqlite'
        self.input = Path(self.directory.name) / 'input.json'
        self.cli('init')

    def cli(self, *args, code=0):
        result = subprocess.run([sys.executable or shutil.which('python3', path='/usr/local/bin:/usr/bin'), '-B', '-m', 'tidalridge', '--db', str(self.db), *args],
                                cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        return json.loads(result.stdout)

    def event(self, entry, code=0):
        self.input.write_text(json.dumps(entry['input']))
        return self.cli(entry['command'], '--input', str(self.input), code=code)

    def check_audit(self, scene):
        report = self.cli('audit', '--scene', scene)
        self.assertTrue(report['ok'])
        self.assertTrue(all(row['difference'] == 0 for row in report['balances'].values()))
        return report

    def test_default_waters_sparingly_before_wave(self):
        self.event(load('delta-water', dict(water=7, quota=2)))
        first = self.event(step('delta-water', 'beat-1', 1, {'A': 2, 'B': 0}, 0,
                                order(0, 5, min_water=6, max_salt=6), order(0, 0)))
        self.assertEqual(first['watering'], {'A': {'litres': 2, 'window': 'pre'},
                                             'B': {'litres': 0, 'window': None}})
        self.assertEqual(first['balances'], {'water': 5, 'quota': 2})
        a = first['segments']['A']
        self.assertEqual((a['water'], a['salt'], a['salinity'], a['cover']), (6, 6, '1', 3))
        self.assertEqual(amounts(first, 'irrigation_water', 'A'), [2])
        self.assertEqual(amounts(first, 'drain_water', 'A'), [0, 0])
        self.assertEqual(amounts(first, 'drain_salt', 'A'), [0, 0])
        second = self.event(step('delta-water', 'beat-2', 2, {'A': 0, 'B': 0}, 0,
                                 order(0, 0, evaporation=1), order(0, 0)))
        a = second['segments']['A']
        self.assertEqual((a['water'], a['salt'], a['cover'], a['vegetation'], a['reasons']),
                         (5, 6, 2, 'STRESSED', ['SALTY']))
        self.assertEqual(second['balances'], {'water': 5, 'quota': 2})
        third = self.event(step('delta-water', 'beat-3', 3, {'A': 0, 'B': 0}, 3,
                                order(0, 0), order(0, 0)))
        self.assertEqual(amounts(third, 'wind_upper', 'A'), [1])
        report = self.check_audit('delta-water')
        self.assertEqual(report['balances']['bucket']['remaining'], 5)
        self.assertEqual(report['balances']['quota']['remaining'], 2)

    def test_salt_preference_flushes_after_wave(self):
        self.event(load('delta-salt', dict(water=7, quota=2)))
        first = self.event(step('delta-salt', 'beat-1', 1, {'A': 2, 'B': 0}, 0,
                                order(0, 5, min_water=6, max_salt=6), order(0, 0), prefer='salt'))
        self.assertEqual(first['watering']['A'], {'litres': 5, 'window': 'post'})
        self.assertEqual(first['balances'], {'water': 2, 'quota': 0})
        a = first['segments']['A']
        self.assertEqual((a['water'], a['salt'], a['cover']), (6, 4, 3))
        self.assertEqual(amounts(first, 'drain_water', 'A'), [0, 3])
        self.assertEqual(amounts(first, 'drain_salt', 'A'), [0, 2])
        second = self.event(step('delta-salt', 'beat-2', 2, {'A': 0, 'B': 0}, 0,
                                 order(0, 0, evaporation=1), order(0, 0)))
        a = second['segments']['A']
        self.assertEqual((a['water'], a['salt'], a['cover'], a['vegetation'], a['reasons']),
                         (5, 4, 3, 'HEALTHY', []))
        third = self.event(step('delta-salt', 'beat-3', 3, {'A': 0, 'B': 0}, 3,
                                order(0, 0), order(0, 0)))
        self.assertEqual(amounts(third, 'wind_upper', 'A'), [0])
        self.check_audit('delta-salt')

    def test_exact_order_window_rejection(self):
        self.event(load('delta-exact', dict(water=7, quota=2)))
        attempt = step('delta-exact', 'beat-1', 1, {'A': 2, 'B': 0}, 0,
                       order(5, 5, window='pre', min_water=6, max_salt=4), order(0, 0))
        self.assertEqual(self.event(attempt, code=2)['error'], 'NO_WATERING_PLAN')
        shown = self.cli('show', '--scene', 'delta-exact')
        self.assertEqual((shown['revision'], shown['balances']), (1, {'water': 7, 'quota': 2}))
        attempt['input']['watering']['A']['window'] = 'post'
        first = self.event(attempt)
        self.assertEqual(first['watering']['A'], {'litres': 5, 'window': 'post'})
        self.assertEqual(sum(amounts(first, 'drain_salt', 'A')), 2)
        self.assertEqual(first['balances'], {'water': 2, 'quota': 0})
        self.assertEqual(tuple(first['segments']['A'][k] for k in ('water', 'salt')), (6, 4))
        self.check_audit('delta-exact')

    def test_shared_bucket_and_quota(self):
        shared_b = dict(SEGMENT_B, water=2, salt=2)
        self.event(load('delta-shared', dict(water=7, quota=2), b=shared_b))
        beat1 = step('delta-shared', 'beat-1', 1, {'A': 2, 'B': 2}, 0,
                     order(5, 5, window='post', min_water=6, max_salt=4),
                     order(0, 5, min_water=6, max_salt=6))
        first = self.event(beat1)
        self.assertEqual(first['watering'], {'A': {'litres': 5, 'window': 'post'},
                                             'B': {'litres': 2, 'window': 'pre'}})
        self.assertEqual(first['balances'], {'water': 0, 'quota': 0})
        self.assertEqual(tuple(first['segments']['B'][k] for k in ('water', 'salt')), (6, 6))
        self.assertEqual(self.event(beat1), first)
        refused = step('delta-shared', 'beat-2', 2, {'A': 0, 'B': 0}, 0,
                       order(1, 1), order(0, 0))
        self.assertEqual(self.event(refused, code=2)['error'], 'NO_WATERING_PLAN')
        shown = self.cli('show', '--scene', 'delta-shared')
        self.assertEqual((shown['revision'], shown['balances']), (2, {'water': 0, 'quota': 0}))
        self.assertEqual(tuple(shown['segments']['A'][k] for k in ('water', 'salt')), (6, 4))
        report = self.check_audit('delta-shared')
        self.assertEqual(report['balances']['bucket']['remaining'], 0)
        self.assertEqual(report['balances']['quota']['remaining'], 0)

    def test_tight_bucket_rejects_combined_orders(self):
        shared_b = dict(SEGMENT_B, water=2, salt=2)
        self.event(load('delta-tight', dict(water=6, quota=2), b=shared_b))
        attempt = step('delta-tight', 'beat-1', 1, {'A': 2, 'B': 2}, 0,
                       order(5, 5, window='post', min_water=6, max_salt=4),
                       order(0, 5, min_water=6, max_salt=6))
        self.assertEqual(self.event(attempt, code=2)['error'], 'NO_WATERING_PLAN')
        shown = self.cli('show', '--scene', 'delta-tight')
        self.assertEqual((shown['revision'], shown['balances']), (1, {'water': 6, 'quota': 2}))
        self.assertEqual(tuple(shown['segments']['A'][k] for k in ('water', 'salt')), (2, 2))
        self.assertEqual(tuple(shown['segments']['B'][k] for k in ('water', 'salt')), (2, 2))
        self.check_audit('delta-tight')

    def test_bucket_and_order_validation(self):
        payload = load('bad-bucket', dict(water=7, quota=2))
        payload['input'].update(mode='roots', segments={
            'A': dict(water=0, salt=0, water_capacity=1, cover=0),
            'B': dict(water=0, salt=0, water_capacity=1, cover=0)})
        self.assertEqual(self.event(payload, code=2)['error'], 'INVALID_BUCKET')
        self.event(load('delta-forms', dict(water=7, quota=2)))
        base = step('delta-forms', 'beat-1', 1, {'A': 0, 'B': 0}, 0, order(0, 0), order(0, 0))
        irrigation = {'A': dict(litres=0, grams_per_litre=0, evaporation=0),
                      'B': dict(litres=0, grams_per_litre=0, evaporation=0)}
        variants = (
            ('INVALID_FIELDS', dict(irrigation=irrigation)),
            ('INVALID_WINDOW', dict(watering={'A': order(0, 1, window='mid'), 'B': order(0, 0)})),
            ('INVALID_WATERING', dict(watering={'A': order(2, 1), 'B': order(0, 0)})),
            ('INVALID_PREFER', dict(prefer='sand')),
        )
        for expected, changes in variants:
            with self.subTest(expected=expected):
                data = json.loads(json.dumps(base['input'])) | changes
                self.assertEqual(self.event(dict(command='step', input=data), code=2)['error'], expected)
        self.event(dict(command='load', input=dict(
            scene='plain-joint', event='start', rules=1, mode='joint', expected_revision=0,
            segments={'A': dict(SEGMENT_A), 'B': dict(SEGMENT_B)})))
        plain = dict(scene='plain-joint', event='beat-1', tick=1, expected_revision=1,
                     wave={'A': 0, 'B': 0}, batches=[], speed=0, direction='AB',
                     clear={'A': False, 'B': False}, irrigation=irrigation)
        accepted = self.event(dict(command='step', input=plain))
        self.assertNotIn('balances', accepted)
        self.assertNotIn('watering', accepted)
        rejected = dict(plain, event='beat-2', tick=2, expected_revision=2,
                        watering={'A': order(0, 0), 'B': order(0, 0)})
        del rejected['irrigation']
        self.assertEqual(self.event(dict(command='step', input=rejected), code=2)['error'],
                         'INVALID_FIELDS')


class PlanSearch(unittest.TestCase):
    def row(self, water=2, salt=2):
        return dict(water=water, salt=salt, water_capacity=6)

    def test_staged_outcome_drains_per_inflow(self):
        # 浪前浇 5 L：淡水侧排 1 L（0 g），浪到后又排 2 L（1 g），最后仍有 5 g 盐。
        self.assertEqual(roots.outcome(self.row(), 2, 5, 'pre', 0), (6, 5, 3, 1))
        # 浪后浇 5 L：浪水先入不排，浇水后一次排 3 L（2 g），最后剩 4 g 盐。
        self.assertEqual(roots.outcome(self.row(), 2, 5, 'post', 0), (6, 4, 3, 2))
        self.assertEqual(roots.outcome(self.row(), 2, 2, 'pre', 0), (6, 6, 0, 0))
        self.assertEqual(roots.outcome(self.row(), 2, 0, None, 1), (3, 6, 0, 0))

    def test_default_prefers_less_water_then_pre_wave(self):
        state = {'A': self.row(), 'B': dict(water=4, salt=0, water_capacity=6)}
        orders = {'A': order(0, 5, min_water=6, max_salt=6), 'B': order(0, 0)}
        wave = {'A': 2, 'B': 0}
        choice = roots.plan(state, wave, orders, 'water', dict(water=7, quota=2))
        self.assertEqual((choice['A']['litres'], choice['A']['window']), (2, 'pre'))
        choice = roots.plan(state, wave, orders, 'salt', dict(water=7, quota=2))
        self.assertEqual((choice['A']['litres'], choice['A']['window']), (5, 'post'))

    def test_shared_balances_gate_combined_orders(self):
        state = {'A': self.row(), 'B': self.row()}
        wave = {'A': 2, 'B': 2}
        orders = {'A': order(5, 5, window='post', min_water=6, max_salt=4),
                  'B': order(0, 5, min_water=6, max_salt=6)}
        choice = roots.plan(state, wave, orders, 'water', dict(water=7, quota=2))
        self.assertEqual((choice['B']['litres'], choice['B']['window']), (2, 'pre'))
        with self.assertRaisesRegex(InputError, 'NO_WATERING_PLAN'):
            roots.plan(state, wave, orders, 'water', dict(water=6, quota=2))
        with self.assertRaisesRegex(InputError, 'NO_WATERING_PLAN'):
            roots.plan(state, wave, orders, 'water', dict(water=7, quota=1))
        idle = order(0, 0)
        only_a = roots.plan(state, wave, orders | {'B': idle}, 'water', dict(water=6, quota=2))
        self.assertEqual(only_a['A']['litres'], 5)
        only_b = roots.plan(state, wave, orders | {'A': idle}, 'water', dict(water=6, quota=2))
        self.assertEqual(only_b['B']['litres'], 2)


if __name__ == '__main__':
    unittest.main()
