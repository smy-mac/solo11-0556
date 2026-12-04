import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest

from tidalridge import audit, coast, storage
from tidalridge.input import InputError

ROOT = Path(__file__).resolve().parents[1]


def fixture(name):
    return json.loads((ROOT / 'fixtures' / f'{name}.json').read_text())['events']


def amounts(receipt, kind, segment=None):
    return [e['amount'] for e in receipt['entries'] if e['kind'] == kind and
            (segment is None or e['segment'] == segment)]


class Baseline(unittest.TestCase):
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

    def play(self, name):
        receipts = [self.event(entry) for entry in fixture(name)]
        self.check_audit(name)
        return receipts

    def check_audit(self, scene):
        report = self.cli('audit', '--scene', scene)
        self.assertTrue(report['ok'])
        self.assertTrue(all(row['difference'] == 0 for row in report['balances'].values()))
        return report

    def test_alpha_storm_rejection_and_later_repair(self):
        _, good = self.play('alpha-normal')
        _, rejected, repaired = self.play('alpha-recovery')
        for receipt in (good, rejected):
            a, b = (receipt['segments'][s] for s in 'AB')
            self.assertEqual((a['upper_c'], b['lower_f'], a['water'], a['salt'], a['cover']), (2, 2, 6, 6, 1))
            self.assertEqual(amounts(receipt, 'drain_water', 'A'), [2])
            self.assertEqual(amounts(receipt, 'drain_salt', 'A'), [2])
            self.assertEqual(amounts(receipt, 'wave_direct', 'A'), [2])
            self.assertEqual(amounts(receipt, 'wave_alongshore', 'A'), [2])
        self.assertEqual(rejected['batches'][0]['reason'], 'EXCEEDS_GAP')
        for receipt, expected in ((good, (7, 3, 'RESTORED', 0)), (rejected, (4, 2, 'CUT', 4)),
                                  (repaired, (7, 3, 'RESTORED', 0))):
            a = receipt['segments']['A']
            self.assertEqual(tuple(a[k] for k in ('lower_f', 'lower_c', 'cliff', 'gap')), expected)
        self.assertEqual(self.cli('show', '--scene', 'alpha-recovery', '--revision', '2'), rejected)

    def test_beta_capacity_and_reverse_loss(self):
        _, good = self.play('beta-normal')
        _, failed, reverse = self.play('beta-reverse')
        for receipt in (good, failed):
            self.assertEqual(amounts(receipt, 'wind_upper', 'A'), [3])
            self.assertEqual(amounts(receipt, 'wind_dune'), [2, 1])
            self.assertEqual(receipt['segments']['A']['cover'], 0)
        for receipt, values in ((good, (4, 1, 0, 2)), (failed, (2, 3, 2, 0)), (reverse, (2, 1, -2, 0))):
            self.assertEqual(tuple(receipt['segments']['B'][k] for k in ('fence', 'dune', 'bed_delta_mm', 'cover')), values)
        a = reverse['segments']['A']
        self.assertEqual((a['upper_f'], a['dune'], a['cover'], a['reasons']), (3, 2, 0, ['BURIAL']))
        self.assertEqual(amounts(reverse, 'wind_dune', 'B'), [2])
        self.assertEqual(sum(e['amount'] for e in reverse['entries'] if e['destination'] == 'wind_loss'), 2)

    def test_gamma_salt_feedback_rollback_reopen_and_retry(self):
        _, good, quiet = self.play('gamma-normal')
        self.assertEqual(amounts(good, 'drain_water', 'A'), [2])
        self.assertEqual(tuple(good['segments']['A'][k] for k in ('water', 'salt', 'cover')), (4, 0, 3))
        self.assertEqual(amounts(quiet, 'wind_upper', 'A'), [0])
        self.assertEqual((quiet['segments']['B']['dune'], quiet['segments']['B']['cover']), (0, 2))
        load, saline, flush = fixture('gamma-flush')
        self.event(load)
        first = self.event(saline)
        self.assertEqual(amounts(first, 'drain_salt', 'A'), [3])
        self.assertEqual(tuple(first['segments']['A'][k] for k in ('upper_f', 'water', 'salt', 'cover')), (4, 4, 9, 1))
        with storage.connect(self.db) as db:
            def interrupt(point):
                self.assertEqual(point, 'after_drift')
                self.assertGreater(db.execute('SELECT COUNT(*) FROM drift_entries WHERE scene=? AND revision=3', ('gamma-flush',)).fetchone()[0], 0)
                self.assertEqual(db.execute('SELECT COUNT(*) FROM roots_entries WHERE scene=? AND revision=3', ('gamma-flush',)).fetchone()[0], 0)
                raise RuntimeError('power loss')
            with self.assertRaisesRegex(RuntimeError, 'power loss'):
                coast.submit(db, flush['command'], flush['input'], fault=interrupt)
        self.assertEqual(self.cli('show', '--scene', 'gamma-flush'), first)
        self.assertEqual(first['segments']['B']['dune'], 0)
        with storage.connect(self.db) as db:
            self.assertIsNone(storage.event_at(db, 'gamma-flush', 3))
            self.assertEqual(storage.rows_at(db, 'drift_entries', 'gamma-flush', 3), [])
        result = self.event(flush)
        a, b = (result['segments'][s] for s in 'AB')
        self.assertEqual((a['water'], a['salt'], a['cover'], a['cover_before'], a['recovered']), (6, 6, 2, 1, True))
        self.assertEqual((b['dune'], b['cover']), (2, 0))
        self.assertEqual(amounts(result, 'wind_upper', 'A'), [2])
        self.assertEqual(amounts(result, 'drain_water', 'A'), [4])
        self.assertEqual(amounts(result, 'drain_salt', 'A'), [3])
        self.assertEqual(result, self.event(flush))
        self.assertEqual(self.check_audit('gamma-flush')['revisions'], 3)

    def test_independent_profile_order_and_remaining_gap(self):
        _, result = self.play('profile-bench')
        self.assertEqual(result['segments']['B']['lower_f'], 2)
        self.assertEqual(amounts(result, 'wave_direct', 'B'), [0])
        self.assertEqual([b['reason'] for b in result['batches']], [None, 'EXCEEDS_GAP', None])
        self.assertEqual([b['gap_before'] for b in result['batches']], [10, 6, 6])
        self.assertEqual(result['segments']['A']['cliff'], 'RESTORED')

    def test_independent_drift_full_clear_and_capture(self):
        _, full, cleared = self.play('drift-bench')
        self.assertEqual(amounts(full, 'bypass', 'B'), [2])
        self.assertEqual(amounts(cleared, 'clearance', 'B'), [2])
        self.assertEqual(amounts(cleared, 'capture', 'B'), [2])
        self.assertEqual(cleared['segments']['B']['dune'], 0)
        self.assertEqual(amounts(cleared, 'wind_dune', 'B'), [2])
        self.assertTrue(cleared['segments']['A']['fence_full'])

    def test_independent_roots_dry_salt_and_equal_thresholds(self):
        _, dry, wet = self.play('roots-bench')
        a = dry['segments']['A']
        self.assertEqual((a['water'], a['salt'], a['salinity'], a['reasons']), (0, 2, None, ['DRY', 'SALTY', 'EXPOSURE']))
        self.assertEqual(dry['segments']['B']['reasons'], ['BURIAL'])
        a = wet['segments']['A']
        self.assertEqual((a['water'], a['salt'], a['salinity'], a['reasons'], a['recovered']), (2, 2, '1', [], True))

    def test_conflicts_and_strict_inputs(self):
        load, tick = fixture('profile-bench')
        self.event(load)
        original = self.event(tick)
        data = tick['input']
        variants = (
            ('EVENT_CONFLICT', dict(wave={'A': 1, 'B': 1})),
            ('TICK_CONFLICT', dict(event='new')),
            ('TICK_CONFLICT', dict(event='new', tick=3, expected_revision=2)),
            ('VERSION_CONFLICT', dict(event='new', tick=2)),
            ('BATCH_CONFLICT', dict(event='new', tick=2, expected_revision=2)),
            ('BATCH_CONFLICT', dict(event='new', tick=2, expected_revision=2, batches=[dict(batch='dup', segment='A', f=0, c=0)] * 2)),
            ('INVALID_INTEGER', dict(event='new', tick=True)),
            ('INVALID_INTEGER', dict(event='new', tick=257)),
            ('INVALID_FIELDS', dict(event='new', extra=0)),
        )
        for expected, changes in variants:
            with self.subTest(expected=expected, changes=changes):
                result = self.event(dict(command='profile', input=data | changes), code=2)
                self.assertEqual(result['error'], expected)
        for payload, expected in (('{"scene":1,"scene":2}', 'DUPLICATE_KEY'), ('{"tick":1.0}', 'INVALID_NUMBER')):
            self.input.write_text(payload)
            self.assertEqual(self.cli('profile', '--input', str(self.input), code=2)['error'], expected)
        self.assertEqual(self.cli('show', '--scene', data['scene']), original)

    def test_batch_precedence_and_command_identity(self):
        load, tick = fixture('profile-bench')
        load['input']['segments']['B']['lower_c'] = 10
        self.event(load)
        batch = lambda key, segment, f, c: dict(batch=key, segment=segment, f=f, c=c)
        tick['input']['batches'] = [batch('stable', 'B', 0, 0), batch('zero', 'A', 0, 0),
                                    batch('size', 'A', 0, 11), batch('mix', 'A', 0, 1),
                                    batch('accept', 'A', 6, 4), batch('late', 'A', 1, 1)]
        result = self.event(tick)
        self.assertEqual([row['reason'] for row in result['batches']],
                         ['NO_CUT', 'NONPOSITIVE', 'EXCEEDS_GAP', 'BAD_MIX', None, 'NO_CUT'])
        self.assertEqual(self.event(dict(tick, command='step'), code=2)['error'], 'EVENT_CONFLICT')
        external = fixture('roots-bench')[1]['input'] | {'scene': 'profile-bench', 'event': 'other'}
        self.assertEqual(self.event(dict(command='roots', input=external), code=2)['error'], 'COMMAND_CONFLICT')
        self.assertEqual(self.event(tick), result)
        self.check_audit('profile-bench')

    def test_water_salt_floor_and_fraction(self):
        load, tick, _ = fixture('roots-bench')
        self.event(load)
        tick['input']['irrigation']['A'] = dict(litres=3, grams_per_litre=1, evaporation=0)
        tick['input']['irrigation']['B'] = dict(litres=0, grams_per_litre=0, evaporation=4)
        tick['input']['bed_delta'] = dict(A=1, B=-1)
        result = self.event(tick)
        a, b = (result['segments'][s] for s in 'AB')
        self.assertEqual(amounts(result, 'drain_salt', 'A'), [0])
        self.assertEqual((a['water'], a['salt'], a['salinity'], a['reasons']), (6, 5, '5/6', []))
        self.assertEqual((b['salinity'], b['reasons']), (None, ['DRY']))
        self.check_audit('roots-bench')

    def test_concurrent_writers_read_after_lock(self):
        load, tick = fixture('alpha-normal')
        self.event(load)
        race = threading.Barrier(2)

        def submit(event):
            with storage.connect(self.db) as db:
                race.wait(timeout=5)
                try:
                    return coast.submit(db, 'step', tick['input'] | {'event': event})['revision']
                except InputError as error:
                    return str(error)

        with ThreadPoolExecutor(2) as pool:
            self.assertCountEqual(list(pool.map(submit, ('first', 'second'))), [2, 'TICK_CONFLICT'])
        self.assertEqual(self.check_audit('alpha-normal')['revisions'], 2)

    def test_audit_detects_first_tampered_entry(self):
        self.play('beta-reverse')
        with storage.connect(self.db) as db:
            db.execute("UPDATE drift_entries SET amount=amount+1 WHERE scene='beta-reverse' AND revision=2 AND kind='wind_upper' AND segment='A'")
        report = self.cli('audit', '--scene', 'beta-reverse', code=1)
        self.assertEqual((report['revision'], report['entity'], report['difference']['delta']), (2, 'drift_entries', 1))

    def test_demo_repeats_and_imports_workspace(self):
        for module in (coast, storage, audit):
            print(module.__file__, flush=True)
            self.assertTrue(Path(module.__file__).resolve().is_relative_to(ROOT / 'tidalridge'))
        first = self.cli('demo')
        self.assertEqual(len(first['scenarios']), 9)
        self.assertEqual(first, self.cli('demo'))
