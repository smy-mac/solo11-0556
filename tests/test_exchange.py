import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


def segment(lower_f, lower_c, target, cliff_gap=1, capacity=4):
    return dict(lower_f=lower_f, lower_c=lower_c, upper_f=0, upper_c=0,
                target=target, cliff_gap=cliff_gap, lower_f_capacity=capacity)


def lesson_load(scene):
    return dict(scene=scene, event='start', rules=1, mode='profile', expected_revision=0,
                segments={'A': segment(4, 2, 6), 'B': segment(4, 2, 8)})


def lesson_tick(scene, event, tick, expected_revision, wave, gates, outfalls, diversion, batches):
    return dict(scene=scene, event=event, tick=tick, expected_revision=expected_revision,
                wave=wave, gates=gates, outfalls=outfalls, diversion=diversion, batches=batches)


def work_order(scene):
    return dict(scene=scene, ticks=[
        dict(wave={'A': 4, 'B': 4}, gates={'AB': 4, 'BA': 4}, outfalls={'A': 0, 'B': 0}, batches=[]),
        dict(wave={'A': 1, 'B': 0}, gates={'AB': 0, 'BA': 0}, outfalls={'A': 1, 'B': 0},
             batches=[dict(batch='fix-a', segment='A', f=1, c=1)]),
    ], require=dict(batches=['fix-a'], restored=['A']))


def amounts(receipt, kind, segment=None):
    return [entry['amount'] for entry in receipt['entries'] if entry['kind'] == kind and
            (segment is None or entry['segment'] == segment)]


class Exchange(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.db = Path(self.directory.name) / 'coast.sqlite'
        self.input = Path(self.directory.name) / 'input.json'
        self.cli('init')

    def cli(self, *args, code=0):
        result = subprocess.run([sys.executable or shutil.which('python3', path='/usr/local/bin:/usr/bin'),
                                 '-B', '-m', 'tidalridge', '--db', str(self.db), *args],
                                cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        return json.loads(result.stdout)

    def submit(self, command, data, code=0):
        self.input.write_text(json.dumps(data))
        return self.cli(command, '--input', str(self.input), code=code)

    def test_plan_then_formal_work_order(self):
        load = self.submit('load', lesson_load('swap-bench'))
        self.assertEqual(load['segments']['A']['cliff'], 'STABLE')
        self.assertEqual(load['segments']['B']['cliff'], 'CUT')
        sheet = self.submit('plan', work_order('swap-bench'))
        self.assertTrue(sheet['ok'])
        first, second = sheet['ticks']
        self.assertEqual(first['diversion'], {'AB': 2, 'BA': 2, 'sea_A': 0, 'sea_B': 0})
        self.assertEqual(second['diversion'], {'AB': 0, 'BA': 0, 'sea_A': 1, 'sea_B': 0})
        # 分流单保留沿途粗砂与施工状态：首拍同步交割使 A 少 1 kg 下滩粗砂并转为 CUT
        self.assertEqual((first['segments']['A']['lower_c'], first['segments']['A']['cliff']), (1, 'CUT'))
        self.assertIsNone(second['batches'][0]['reason'])
        self.assertEqual(second['segments']['A']['cliff'], 'RESTORED')
        # 试排不占修订
        self.assertEqual(self.cli('show', '--scene', 'swap-bench')['revision'], 1)
        # 按试排结果正式办完首拍
        receipt1 = self.submit('profile', first['input'])
        self.assertEqual(receipt1['revision'], 2)
        self.assertEqual(amounts(receipt1, 'exchange', 'A'), [2])
        self.assertEqual(amounts(receipt1, 'exchange', 'B'), [2])
        self.assertEqual(amounts(receipt1, 'outfall'), [0, 0])
        self.assertEqual(amounts(receipt1, 'wave_sort'), [1, 1])
        a, b = (receipt1['segments'][s] for s in 'AB')
        self.assertEqual((a['lower_f'], a['lower_c'], a['upper_c'], a['cliff']), (4, 1, 1, 'CUT'))
        self.assertEqual((b['lower_f'], b['lower_c'], b['upper_c'], b['cliff']), (4, 1, 1, 'CUT'))
        # 关库重开后再报次拍（每条 CLI 都是全新连接），同一次报拍给 B 追加一批
        followup = dict(second['input'],
                        batches=second['input']['batches'] + [dict(batch='fill-b', segment='B', f=1, c=1)])
        receipt2 = self.submit('profile', followup)
        self.assertEqual([row['batch'] for row in receipt2['batches']], ['fix-a', 'fill-b'])
        self.assertEqual([row['reason'] for row in receipt2['batches']], [None, 'EXCEEDS_CAPACITY'])
        a, b = (receipt2['segments'][s] for s in 'AB')
        self.assertEqual((a['lower_f'], a['lower_c'], a['cliff']), (4, 2, 'RESTORED'))
        # B 仍有总量缺口且处于切崖，但细沙已满仓，拒收后两种下滩库存保持不动
        self.assertEqual((b['lower_f'], b['lower_c'], b['upper_c'], b['cliff']), (4, 1, 1, 'CUT'))
        self.assertEqual(amounts(receipt2, 'outfall', 'A'), [1])
        self.assertEqual(amounts(receipt2, 'nourishment', 'A'), [1, 1])
        self.assertEqual(amounts(receipt2, 'nourishment', 'B'), [])
        # 重送首拍取回原回执
        self.assertEqual(self.submit('profile', first['input']), receipt1)
        # audit 重演所办工单且守恒差额为零
        report = self.cli('audit', '--scene', 'swap-bench')
        self.assertTrue(report['ok'])
        self.assertEqual(report['revisions'], 3)
        self.assertTrue(all(row['difference'] == 0 for row in report['balances'].values()))

    def test_plan_waits_for_room_without_commitments(self):
        self.submit('load', lesson_load('swap-wait'))
        order = dict(scene='swap-wait', ticks=[work_order('swap-wait')['ticks'][0]],
                     require=dict(batches=[], restored=[]))
        sheet = self.submit('plan', order)
        self.assertTrue(sheet['ok'])
        (tick,) = sheet['ticks']
        # 默认建议等有收砂空位再送：保住 A 的下滩粗砂，A 当拍仍为 STABLE
        self.assertEqual(tick['diversion'], {'AB': 0, 'BA': 0, 'sea_A': 0, 'sea_B': 0})
        self.assertEqual([e['amount'] for e in tick['entries'] if e['kind'] == 'exchange'], [0, 0])
        a = tick['segments']['A']
        self.assertEqual((a['lower_f'], a['lower_c'], a['cliff']), (4, 2, 'STABLE'))

    def test_plan_reports_infeasible_order(self):
        self.submit('load', lesson_load('swap-stuck'))
        order = dict(scene='swap-stuck',
                     ticks=[dict(wave={'A': 4, 'B': 4}, gates={'AB': 4, 'BA': 4},
                                 outfalls={'A': 0, 'B': 0},
                                 batches=[dict(batch='fix-a', segment='A', f=1, c=1)])],
                     require=dict(batches=['fix-a'], restored=[]))
        sheet = self.submit('plan', order)
        self.assertFalse(sheet['ok'])
        self.assertEqual(sheet['reason'], 'INFEASIBLE_PLAN')
        self.assertEqual(self.cli('show', '--scene', 'swap-stuck')['revision'], 1)

    def test_greedy_and_wide_first_ticks_fall_short(self):
        # 先办最稳妥的首拍再逐拍补救：A 到次拍只缺 1 kg，拒掉 2 kg 料批
        self.submit('load', lesson_load('swap-greedy'))
        self.submit('profile', lesson_tick('swap-greedy', 'beat-1', 1, 1, {'A': 4, 'B': 4},
                                           {'AB': 4, 'BA': 4}, {'A': 0, 'B': 0},
                                           {'AB': 0, 'BA': 0, 'sea_A': 0, 'sea_B': 0}, []))
        receipt = self.submit('profile', lesson_tick('swap-greedy', 'beat-2', 2, 2, {'A': 1, 'B': 0},
                                                     {'AB': 0, 'BA': 0}, {'A': 1, 'B': 0},
                                                     {'AB': 0, 'BA': 0, 'sea_A': 1, 'sea_B': 0},
                                                     [dict(batch='fix-a', segment='A', f=1, c=1)]))
        self.assertEqual(receipt['batches'][0]['reason'], 'EXCEEDS_GAP')
        self.assertEqual(receipt['segments']['A']['cliff'], 'CUT')
        # 首拍两方向全开 4 kg：次拍虽能接料，却还差 1 kg 才能恢复
        self.submit('load', lesson_load('swap-wide'))
        self.submit('profile', lesson_tick('swap-wide', 'beat-1', 1, 1, {'A': 4, 'B': 4},
                                           {'AB': 4, 'BA': 4}, {'A': 0, 'B': 0},
                                           {'AB': 4, 'BA': 4, 'sea_A': 0, 'sea_B': 0}, []))
        receipt = self.submit('profile', lesson_tick('swap-wide', 'beat-2', 2, 2, {'A': 1, 'B': 0},
                                                     {'AB': 0, 'BA': 0}, {'A': 1, 'B': 0},
                                                     {'AB': 0, 'BA': 0, 'sea_A': 1, 'sea_B': 0},
                                                     [dict(batch='fix-a', segment='A', f=1, c=1)]))
        self.assertIsNone(receipt['batches'][0]['reason'])
        a = receipt['segments']['A']
        self.assertEqual((a['cliff'], a['gap']), ('CUT', 1))

    def test_one_way_without_room_rolls_back(self):
        self.submit('load', lesson_load('swap-oneway'))
        data = lesson_tick('swap-oneway', 'beat-1', 1, 1, {'A': 4, 'B': 4}, {'AB': 4, 'BA': 4},
                           {'A': 0, 'B': 0}, {'AB': 2, 'BA': 0, 'sea_A': 0, 'sea_B': 0}, [])
        for _ in range(2):
            self.assertEqual(self.submit('profile', data, code=2)['error'], 'INFEASIBLE_DIVERSION')
        shown = self.cli('show', '--scene', 'swap-oneway')
        self.assertEqual(shown['revision'], 1)
        for row in shown['segments'].values():
            self.assertEqual((row['lower_f'], row['lower_c'], row['upper_c']), (4, 2, 0))
        # 整拍退回不留事件，同一事件键改正为同步交割后可成功
        fixed = dict(data, diversion={'AB': 2, 'BA': 2, 'sea_A': 0, 'sea_B': 0})
        self.assertEqual(self.submit('profile', fixed)['revision'], 2)

    def test_received_sand_cannot_be_resent(self):
        load = lesson_load('swap-pass')
        load['segments']['A'] = segment(0, 0, 1)
        self.submit('load', load)
        base = dict(wave={'A': 4, 'B': 4}, gates={'AB': 4, 'BA': 4}, outfalls={'A': 0, 'B': 0})
        stuck = lesson_tick('swap-pass', 'beat-1', 1, 1, diversion={'AB': 1, 'BA': 1, 'sea_A': 0, 'sea_B': 0},
                            batches=[], **base)
        self.assertEqual(self.submit('profile', stuck, code=2)['error'], 'INFEASIBLE_DIVERSION')
        oneway = dict(stuck, diversion={'AB': 0, 'BA': 2, 'sea_A': 0, 'sea_B': 0})
        receipt = self.submit('profile', oneway)
        a, b = (receipt['segments'][s] for s in 'AB')
        self.assertEqual((a['lower_f'], b['lower_f']), (2, 2))
        self.assertEqual((b['lower_c'], b['upper_c']), (1, 1))

    def test_lesson_input_validation(self):
        over = lesson_load('swap-over')
        over['segments']['A']['lower_f'] = 5
        self.assertEqual(self.submit('load', over, code=2)['error'], 'INVALID_CAPACITY')
        half = lesson_load('swap-half')
        del half['segments']['B']['lower_f_capacity']
        self.assertEqual(self.submit('load', half, code=2)['error'], 'INVALID_FIELDS')
        joint = lesson_load('swap-joint')
        joint['mode'] = 'joint'
        for row in joint['segments'].values():
            row.update(dune=0, fence=0, fence_capacity=0, water=0, salt=0, water_capacity=1, cover=0)
        self.assertEqual(self.submit('load', joint, code=2)['error'], 'INVALID_FIELDS')
        self.submit('load', lesson_load('swap-valid'))
        tick = lesson_tick('swap-valid', 'beat-1', 1, 1, {'A': 4, 'B': 4}, {'AB': 4, 'BA': 4},
                           {'A': 0, 'B': 0}, {'AB': 0, 'BA': 0, 'sea_A': 0, 'sea_B': 0}, [])
        for changes, error in (
            (dict(wave={'A': 5, 'B': 4}), 'INVALID_INTEGER'),
            (dict(gates={'AB': 5, 'BA': 4}), 'INVALID_INTEGER'),
            (dict(diversion={'AB': 0, 'BA': 0, 'sea_A': 5, 'sea_B': 0}), 'INVALID_INTEGER'),
        ):
            self.assertEqual(self.submit('profile', tick | changes, code=2)['error'], error)
        missing = {k: v for k, v in tick.items() if k != 'diversion'}
        self.assertEqual(self.submit('profile', missing, code=2)['error'], 'INVALID_FIELDS')
        # 普通场景继续用现有口径，不接受课目字段
        plain = lesson_load('plain-bench')
        for row in plain['segments'].values():
            del row['lower_f_capacity']
        self.submit('load', plain)
        gated = dict(scene='plain-bench', event='beat-1', tick=1, expected_revision=1,
                     wave={'A': 0, 'B': 0}, gates={'AB': 0, 'BA': 0}, batches=[])
        self.assertEqual(self.submit('profile', gated, code=2)['error'], 'INVALID_FIELDS')
        normal = dict(scene='plain-bench', event='beat-1', tick=1, expected_revision=1,
                      wave={'A': 4, 'B': 0}, batches=[])
        self.assertEqual(self.submit('profile', normal)['revision'], 2)
        self.assertEqual(self.submit('plan', work_order('plain-bench'), code=2)['error'], 'COMMAND_CONFLICT')
        self.assertEqual(self.submit('plan', work_order('no-such'), code=2)['error'], 'UNKNOWN_SCENE')

    def test_plan_input_validation(self):
        self.submit('load', lesson_load('swap-form'))
        order = work_order('swap-form')
        duplicate = work_order('swap-form')
        duplicate['ticks'][0]['batches'] = [dict(batch='fix-a', segment='A', f=1, c=1)]
        wave_high = work_order('swap-form')
        wave_high['ticks'][0]['wave']['A'] = 5
        for changed, error in (
            (dict(order, ticks=[]), 'INVALID_TICKS'),
            (dict(order, ticks=order['ticks'] * 3), 'INVALID_TICKS'),
            (duplicate, 'INVALID_BATCHES'),
            (wave_high, 'INVALID_INTEGER'),
            (dict(order, require=dict(batches=['nope'], restored=[])), 'INVALID_REQUIRE'),
            (dict(order, require=dict(batches=[], restored=['C'])), 'INVALID_REQUIRE'),
        ):
            with self.subTest(error=error):
                self.assertEqual(self.submit('plan', changed, code=2)['error'], error)
        self.assertEqual(self.cli('show', '--scene', 'swap-form')['revision'], 1)


if __name__ == '__main__':
    unittest.main()
