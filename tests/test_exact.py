"""精确排盐结算与整克交班单的验收测试（仅用标准库，经本地入口）。"""
import json
from fractions import Fraction
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from tidalridge import audit, handover, storage

ROOT = Path(__file__).resolve().parents[1]
JOINT_BASE = dict(lower_f=0, lower_c=0, upper_f=0, upper_c=0, target=10, cliff_gap=4,
                  dune=0, fence=0, fence_capacity=0, water=2, salt=1, water_capacity=2, cover=1)
ZERO_IRR = dict(litres=0, grams_per_litre=0, evaporation=0)


def drain_amounts(receipt):
    return {entry['segment']: entry['amount']
            for entry in receipt['entries'] if entry['kind'] == 'drain_salt'}


def grams_plan(receipt):
    return [(line['A']['grams'], line['B']['grams']) for line in receipt['lines']]


class ExactLedgerCase(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.db = Path(self.directory.name) / 'coast.sqlite'
        self.input = Path(self.directory.name) / 'input.json'
        self.cli('init')

    def cli(self, *args, code=0):
        result = subprocess.run(
            [sys.executable or shutil.which('python3', path='/usr/local/bin:/usr/bin'),
             '-B', '-m', 'tidalridge', '--db', str(self.db), *args],
            cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        return json.loads(result.stdout)

    def _submit(self, payload, code):
        command = payload.pop('__command__')
        self.input.write_text(json.dumps(payload))
        result = subprocess.run(
            [sys.executable or shutil.which('python3', path='/usr/local/bin:/usr/bin'),
             '-B', '-m', 'tidalridge', '--db', str(self.db), command, '--input', str(self.input)],
            cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        return json.loads(result.stdout)

    def load(self, scene, rules=2, segments=None, mode='joint'):
        payload = dict(__command__='load', scene=scene, event='start', rules=rules, mode=mode,
                       expected_revision=0, segments=segments or {'A': dict(JOINT_BASE), 'B': dict(JOINT_BASE)})
        return self._submit(payload, 0)

    def step(self, scene, tick, irr_a, irr_b=None, speed=0, direction='AB', wave=None):
        payload = dict(__command__='step', scene=scene, event=f'beat-{tick}', tick=tick,
                       expected_revision=tick, wave=wave or {'A': 0, 'B': 0}, batches=[],
                       speed=speed, direction=direction,
                       clear={'A': False, 'B': False},
                       irrigation={'A': dict(ZERO_IRR, **irr_a), 'B': dict(ZERO_IRR, **(irr_b or {}))})
        return self._submit(payload, 0)

    def handover(self, scene, sheet, last_tick, priority=None, code=0):
        payload = dict(__command__='handover', scene=scene, sheet=sheet, last_tick=last_tick)
        if priority is not None:
            payload['priority'] = priority
        return self._submit(payload, code)

    def check_audit(self, scene):
        report = self.cli('audit', '--scene', scene)
        self.assertTrue(report['ok'], report)
        for ledger in report['balances'].values():
            self.assertIn(ledger['difference'], (0, '0'))
        return report

    # --- 场景 3：beta-reverse 联合建场数据，两种优先原则 -----------------
    def test_two_beat_exact_drains_and_both_priority_sheets(self):
        self.load('exact-joint')
        first = self.step('exact-joint', 1, dict(litres=1), dict(litres=2))
        second = self.step('exact-joint', 2, dict(litres=1), dict(litres=1, grams_per_litre=1))
        self.assertEqual(drain_amounts(first), {'A': '1/3', 'B': '1/2'})
        self.assertEqual(drain_amounts(second), {'A': '2/9', 'B': '1/2'})
        # 排出与留存盐都以最简分数字符串入账，可无损读取。
        self.assertEqual(first['segments']['A']['salt'], '2/3')
        self.assertEqual(second['segments']['A']['salt'], '4/9')
        self.assertEqual(second['segments']['A']['salinity'], '2/9')
        sheet = self.handover('exact-joint', 'shift-1', 2)
        # 默认优先逐笔分录绝对误差：(1,0)、(0,1)。
        self.assertEqual(sheet['priority'], 'entry_line_abs_error')
        self.assertEqual(grams_plan(sheet), [(1, 0), (0, 1)])
        # 办理结果里看得到另一原则的取舍：累计原则给出 (0,1)、(1,0)。
        self.assertEqual(grams_plan(sheet['scores']['cumulative']), [(0, 1), (1, 0)])
        self.assertEqual(grams_plan(sheet['scores']['entry']), [(1, 0), (0, 1)])
        # 两份回执各自带回本原则的整段误差，可独立复算。
        self.assertEqual(sheet['scores']['entry']['absolute_error'], '17/9')
        self.assertEqual(sheet['scores']['cumulative']['absolute_error'], '23/18')
        # 显式选累计原则（独立场景，避免与已签单的续办链冲突）。
        self.load('exact-joint-cum')
        self.step('exact-joint-cum', 1, dict(litres=1), dict(litres=2))
        self.step('exact-joint-cum', 2, dict(litres=1), dict(litres=1, grams_per_litre=1))
        cumulative_sheet = self.handover('exact-joint-cum', 'shift-cum', 2, priority='cumulative')
        self.assertEqual(cumulative_sheet['priority'], 'cumulative_abs_error')
        self.assertEqual(grams_plan(cumulative_sheet), [(0, 1), (1, 0)])
        # 原请求重取返回同一张单；异文冲突。
        self.assertEqual(self.handover('exact-joint', 'shift-1', 2), sheet)
        conflict = self.handover('exact-joint', 'shift-1', 2, priority='cumulative', code=2)
        self.assertEqual(conflict['error'], 'HANDOVER_CONFLICT')
        self.check_audit('exact-joint')

    def test_each_gram_is_floor_or_ceil_and_cumulative_constraints_hold(self):
        self.load('exact-joint')
        self.step('exact-joint', 1, dict(litres=1), dict(litres=2))
        self.step('exact-joint', 2, dict(litres=1), dict(litres=1, grams_per_litre=1))
        sheet = self.handover('exact-joint', 'shift-1', 2)
        actuals = {1: {'A': Fraction(1, 3), 'B': Fraction(1, 2)},
                   2: {'A': Fraction(2, 9), 'B': Fraction(1, 2)}}
        run = {'A': 0, 'B': 0}
        run_actual = {'A': Fraction(0), 'B': Fraction(0)}
        for line in sheet['lines']:
            tick = line['tick']
            for segment in ('A', 'B'):
                drained = actuals[tick][segment]
                grams = line[segment]['grams']
                self.assertIn(grams, (drained.numerator // drained.denominator,
                                      -(-drained.numerator // drained.denominator)))
                run[segment] += grams
                run_actual[segment] += drained
            for segment in ('A', 'B'):
                floor = run_actual[segment].numerator // run_actual[segment].denominator
                ceil = -(-run_actual[segment].numerator // run_actual[segment].denominator)
                self.assertGreaterEqual(run[segment], floor)
                self.assertLessEqual(run[segment], ceil)
            total_actual = run_actual['A'] + run_actual['B']
            self.assertEqual(run['A'] + run['B'], handover.half_up(total_actual))

    # --- 场景 4：已签前缀约束续办，空白整段给出不同分配 -----------------
    def test_signed_prefix_blocks_continuation_but_blank_segment_solves(self):
        self.load('prefix-scene')
        self.step('prefix-scene', 1, dict(litres=2), dict(litres=2))
        first = self.handover('prefix-scene', 'first', 1)
        first_grams = grams_plan(first)[0]
        # 稳定平局：首拍 1 g 给 A。
        self.assertEqual(first_grams, (1, 0))
        winner = 'A' if first_grams[0] else 'B'
        # 重开库：仅续灌拿到 1 g 的那一岸。
        with storage.connect(self.db) as db:
            self.assertTrue(storage.event_at(db, 'prefix-scene') is not None)
        self.step('prefix-scene', 2,
                  dict(litres=1, grams_per_litre=1) if winner == 'A' else {},
                  dict(litres=1, grams_per_litre=1) if winner == 'B' else {})
        refused = self.handover('prefix-scene', 'continuation', 2, code=2)
        self.assertEqual(refused['error'], 'HANDOVER_INFEASIBLE')
        # 旧单按原请求重取，精确实账仍可查。
        self.assertEqual(self.handover('prefix-scene', 'first', 1), first)
        shown = self.cli('show', '--scene', 'prefix-scene')
        self.assertIsInstance(shown['segments']['A']['salt'], str)
        self.check_audit('prefix-scene')
        # 同样两拍从空白交班单整段办理：首拍 1 g 给另一岸、次拍给实排岸。
        self.load('blank-scene')
        self.step('blank-scene', 1, dict(litres=2), dict(litres=2))
        if winner == 'A':
            self.step('blank-scene', 2, dict(litres=1, grams_per_litre=1), {})
        else:
            self.step('blank-scene', 2, {}, dict(litres=1, grams_per_litre=1))
        blank = self.handover('blank-scene', 'whole', 2)
        # 首拍 1 g 给另一岸，次拍给实排岸（续灌岸）。
        if winner == 'A':
            expected = [(0, 1), (1, 0)]
        else:
            expected = [(1, 0), (0, 1)]
        self.assertEqual(grams_plan(blank), expected)
        # 两拍累计：实排岸恰为 1 g、另一岸为 1/2，合计四舍五入 2 g。
        totals = {'A': 0, 'B': 0}
        for g_a, g_b in expected:
            totals['A'] += g_a
            totals['B'] += g_b
        self.assertEqual(totals[winner], 1)
        self.assertEqual(totals['A'] + totals['B'], 2)

    def test_reopened_database_never_reallocates_old_sheet(self):
        self.load('reopen-scene')
        self.step('reopen-scene', 1, dict(litres=2), dict(litres=2))
        sheet = self.handover('reopen-scene', 'fixed', 1)
        with storage.connect(self.db) as db:
            before = [dict(r) for r in db.execute(
                'SELECT * FROM handover_lines WHERE scene=? ORDER BY tick, segment', ('reopen-scene',))]
        # 重新打开库后用同一请求重取，克数一字不改。
        with storage.connect(self.db) as db:
            self.assertEqual(handover.issue(db, dict(scene='reopen-scene', sheet='fixed', last_tick=1)), sheet)
        with storage.connect(self.db) as db:
            after = [dict(r) for r in db.execute(
                'SELECT * FROM handover_lines WHERE scene=? ORDER BY tick, segment', ('reopen-scene',))]
        self.assertEqual(before, after)

    # --- 场景 5：精确盐账纠正盐胁迫并改变下一拍起沙 --------------------
    def test_exact_salt_feeds_cover_and_next_beat_drift(self):
        seg_a = dict(JOINT_BASE, upper_f=8, cover=0)
        seg_b = dict(JOINT_BASE, upper_f=0, cover=0)
        self.load('drift-coupling', segments={'A': seg_a, 'B': seg_b})
        receipt = None
        for tick, concentration in ((1, 1), (2, 0), (3, 2)):
            receipt = self.step('drift-coupling', tick, dict(litres=1, grams_per_litre=concentration))
        a = receipt['segments']['A']
        self.assertEqual((a['salt'], a['cover']), ('52/27', 3))
        fourth = self.step('drift-coupling', 4, {}, speed=3, direction='BA')
        self.assertEqual(fourth['segments']['A']['upper_f'], 8)
        self.check_audit('drift-coupling')

    def test_legacy_rules_keep_integer_floor_and_old_cover_path(self):
        seg_a = dict(JOINT_BASE, upper_f=8, cover=0)
        seg_b = dict(JOINT_BASE, upper_f=0, cover=0)
        self.load('legacy-coupling', rules=1, segments={'A': seg_a, 'B': seg_b})
        receipt = None
        for tick, concentration in ((1, 1), (2, 0), (3, 2)):
            receipt = self.step('legacy-coupling', tick, dict(litres=1, grams_per_litre=concentration))
        a = receipt['segments']['A']
        self.assertEqual((a['salt'], a['cover']), (3, 1))
        fourth = self.step('legacy-coupling', 4, {}, speed=3, direction='BA')
        self.assertEqual(fourth['segments']['A']['upper_f'], 6)
        # rules 1 回执保持整数，没有分数字符串。
        self.assertIsInstance(a['salt'], int)
        self.check_audit('legacy-coupling')

    def test_rules_two_requires_joint_scene(self):
        seg = {'A': dict(water=0, salt=0, water_capacity=1, cover=0),
               'B': dict(water=0, salt=0, water_capacity=1, cover=0)}
        payload = dict(__command__='load', scene='solo', event='start', rules=2, mode='roots',
                       expected_revision=0, segments=seg)
        self.assertEqual(self._submit(payload, 2)['error'], 'INVALID_RULES')

    def test_audit_flags_tampered_signed_gram_despite_conserved_salt(self):
        self.load('audit-scene')
        self.step('audit-scene', 1, dict(litres=1), dict(litres=2))
        self.step('audit-scene', 2, dict(litres=1), dict(litres=1, grams_per_litre=1))
        self.handover('audit-scene', 'shift', 2)
        self.assertTrue(self.cli('audit', '--scene', 'audit-scene')['ok'])
        with storage.connect(self.db) as db:
            db.execute("UPDATE handover_lines SET grams=grams+1 WHERE scene='audit-scene' "
                       "AND sheet='shift' AND tick=1 AND segment='B'")
        report = self.cli('audit', '--scene', 'audit-scene', code=1)
        self.assertFalse(report['ok'])
        self.assertEqual(report['entity'], 'handover_lines')

    def test_zero_water_beat_drains_no_salt_and_uses_fraction_ledger(self):
        seg = {'A': dict(JOINT_BASE, water=0, salt=0), 'B': dict(JOINT_BASE, water=0, salt=0)}
        self.load('dry-scene', segments=seg)
        receipt = self.step('dry-scene', 1, {}, {})
        self.assertEqual(drain_amounts(receipt), {'A': '0', 'B': '0'})
        self.assertIsNone(receipt['segments']['A']['salinity'])
        self.check_audit('dry-scene')


if __name__ == '__main__':
    unittest.main()
