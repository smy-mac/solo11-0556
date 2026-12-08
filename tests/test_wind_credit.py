import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from tidalridge import audit, storage, wind_credit
from tidalridge.input import InputError

SEGMENTS = {
    'A': dict(lower_f=0, lower_c=0, upper_f=8, upper_c=0, target=10, cliff_gap=4,
              dune=2, fence=0, fence_capacity=0, water=4, salt=0, water_capacity=6, cover=1),
    'B': dict(lower_f=0, lower_c=0, upper_f=0, upper_c=0, target=10, cliff_gap=4,
              dune=1, fence=4, fence_capacity=4, water=4, salt=0, water_capacity=6, cover=1),
}


def load_input(scene):
    return dict(scene=scene, event='start', rules=1, mode='joint', expected_revision=0,
                segments=json.loads(json.dumps(SEGMENTS)))


def beat(scene, tick, expected, clear_b=False, litres=0, evaporation=0, speed=4):
    return dict(scene=scene, event=f'beat-{tick}', tick=tick, expected_revision=expected,
                wave=dict(A=0, B=0), batches=[], speed=speed, direction='AB',
                clear=dict(A=False, B=clear_b),
                irrigation=dict(A=dict(litres=0, grams_per_litre=0, evaporation=0),
                                B=dict(litres=litres, grams_per_litre=0, evaporation=evaporation)))


def book_payload(book, scene, items, last_tick=2):
    return dict(book=book, scene=scene, first_tick=1, last_tick=last_tick, segment='B', items=items)


ROUND1_ITEMS = [
    dict(team='fence', tick=1, segment='B', field='clear', actual=True, replacement=False),
    dict(team='water', tick=1, segment='B', field='litres', actual=3, replacement=0),
]
ROUND2_ITEMS = [
    dict(team='water', tick=1, segment='B', field='litres', actual=3, replacement=0),
    dict(team='moist', tick=1, segment='B', field='evaporation', actual=0, replacement=3),
]


class CreditLedger(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / 'coast.sqlite'
        with storage.connect(self.path) as db:
            storage.init(db)

    def play(self, scene, clear_b, litres, evaporation, second_speed=1):
        with storage.connect(self.path) as db:
            from tidalridge import coast
            coast.submit(db, 'load', load_input(scene))
            coast.submit(db, 'step', beat(scene, 1, 1, clear_b, litres, evaporation, speed=4))
            coast.submit(db, 'step', beat(scene, 2, 2, False, 0, 0, speed=second_speed))

    def open(self, scene, items, book='ledger'):
        with storage.connect(self.path) as db:
            return wind_credit.open_book(db, book_payload(book, scene, items))

    def losses(self, view):
        return {row['mask']: [(tick['tick'], tick['wind_loss']) for tick in row['ticks']]
                for row in view['replays']}

    def credit(self, view):
        return {row['mask']: row['credit_kg'] for row in view['replays']}

    def test_round1_replay_chain_recomputes_cover_and_wind_loss(self):
        self.play('r1', clear_b=True, litres=3, evaporation=3)
        view = self.open('r1', ROUND1_ITEMS)
        # 共同基线与两种单作业版本：B 首拍外失 1，覆盖掉到 0，次拍再失 1。
        self.assertEqual(self.losses(view), {
            0: [(1, 1), (2, 1)], 1: [(1, 1), (2, 1)], 2: [(1, 1), (2, 1)],
            3: [(1, 1), (2, 0)],
        })
        self.assertEqual(self.credit(view), {0: 0, 1: 0, 2: 0, 3: 1})

    def test_round1_solo_orders_rejected_joint_signed(self):
        self.play('r1', clear_b=True, litres=3, evaporation=3)
        self.open('r1', ROUND1_ITEMS)
        with storage.connect(self.path) as db:
            with self.assertRaisesRegex(InputError, 'CREDIT_EXCEEDED'):
                wind_credit.sign_order(db, dict(book='ledger', order='fence-only', items=[0], kg=1))
            with self.assertRaisesRegex(InputError, 'CREDIT_EXCEEDED'):
                wind_credit.sign_order(db, dict(book='ledger', order='water-only', items=[1], kg=1))
            joint = wind_credit.sign_order(
                db, dict(book='ledger', order='joint', items=[0, 1], kg=1))
            self.assertEqual((joint['kg'], joint['mask'], joint['teams'], joint['redeemed']),
                             (1, 3, ['fence', 'water'], 0))
            # 已登记作业只能进一张单。
            with self.assertRaisesRegex(InputError, 'CREDIT_ITEM_TAKEN'):
                wind_credit.sign_order(db, dict(book='ledger', order='again', items=[0], kg=1))

    def test_round1_joint_requires_both_teams_to_redeem(self):
        self.play('r1', clear_b=True, litres=3, evaporation=3)
        self.open('r1', ROUND1_ITEMS)
        with storage.connect(self.path) as db:
            wind_credit.sign_order(db, dict(book='ledger', order='joint', items=[0, 1], kg=1))
            with self.assertRaisesRegex(InputError, 'CREDIT_REDEMPTION_TEAMS'):
                wind_credit.redeem_order(
                    db, dict(book='ledger', order='joint', teams=['fence']))
            receipt = wind_credit.redeem_order(
                db, dict(book='ledger', order='joint', teams=['fence', 'water']))
            self.assertEqual(receipt['redeemed'], 1)
            # 核销后仍占额度，重复核销幂等。
            again = wind_credit.redeem_order(
                db, dict(book='ledger', order='joint', teams=['water', 'fence']))
            self.assertEqual(again['redeemed'], 1)
            # 核销后仍占额度：作业已在单上，再签直接被占用检查挡住。
            with self.assertRaisesRegex(InputError, 'CREDIT_ITEM_TAKEN'):
                wind_credit.sign_order(db, dict(book='ledger', order='second', items=[0], kg=1))

    def test_round2_each_action_alone_worth_one_but_together_only_one(self):
        self.play('r2', clear_b=True, litres=3, evaporation=0)
        view = self.open('r2', ROUND2_ITEMS)
        self.assertEqual(self.credit(view), {0: 0, 1: 1, 2: 1, 3: 1})
        self.assertEqual(self.losses(view)[0], [(1, 1), (2, 1)])
        for mask in (1, 2, 3):
            self.assertEqual(self.losses(view)[mask], [(1, 1), (2, 0)])

    def test_round2_signed_solo_blocks_second_solo_after_reopen(self):
        self.play('r2', clear_b=True, litres=3, evaporation=0)
        self.open('r2', ROUND2_ITEMS)
        with storage.connect(self.path) as db:
            wind_credit.sign_order(db, dict(book='ledger', order='w', items=[0], kg=1))
            wind_credit.redeem_order(db, dict(book='ledger', order='w', teams=['water']))
        # 关库重开：第二队单独复算也是 1，但全体合计只有 1，必须退回。
        with storage.connect(self.path) as db:
            with self.assertRaisesRegex(InputError, 'CREDIT_EXCEEDED'):
                wind_credit.sign_order(db, dict(book='ledger', order='m', items=[1], kg=1))
            # 重送已办申请：同单幂等，不新增额度。
            repeat = wind_credit.sign_order(db, dict(book='ledger', order='w', items=[0], kg=1))
            self.assertEqual(repeat['redeemed'], 1)
            view = wind_credit.show_book(db, 'ledger')
            self.assertEqual([(o['order'], o['redeemed']) for o in view['orders']], [('w', 1)])

    def test_round2_joint_book_solo_redemption_fails_then_joint_succeeds(self):
        self.play('r2b', clear_b=True, litres=3, evaporation=0)
        self.open('r2b', ROUND2_ITEMS)
        with storage.connect(self.path) as db:
            wind_credit.sign_order(db, dict(book='ledger', order='joint', items=[0, 1], kg=1))
            with self.assertRaisesRegex(InputError, 'CREDIT_REDEMPTION_TEAMS'):
                wind_credit.redeem_order(
                    db, dict(book='ledger', order='joint', teams=['water']))
            receipt = wind_credit.redeem_order(
                db, dict(book='ledger', order='joint', teams=['water', 'moist']))
            self.assertEqual(receipt['redeemed'], 1)
        with storage.connect(self.path) as db:
            view = wind_credit.show_book(db, 'ledger')
            self.assertEqual(len(view['orders']), 1)
            self.assertEqual(view['orders'][0]['redeemed'], 1)

    def test_subset_constraints_catch_every_overclaim(self):
        self.play('r2c', clear_b=True, litres=3, evaporation=0)
        self.open('r2c', ROUND2_ITEMS)
        with storage.connect(self.path) as db:
            wind_credit.sign_order(db, dict(book='ledger', order='w', items=[0], kg=1))
            # 票面超过自身组合复算成效。
            with self.assertRaisesRegex(InputError, 'CREDIT_EXCEEDED'):
                wind_credit.sign_order(db, dict(book='ledger', order='m-big', items=[1], kg=2))
            # 零或负票面非法。
            with self.assertRaises(InputError):
                wind_credit.sign_order(db, dict(book='ledger', order='zero', items=[1], kg=0))
            # 全体合计 1 已被占满：第二张 1 kg 单即使各自成立也退。
            with self.assertRaisesRegex(InputError, 'CREDIT_EXCEEDED'):
                wind_credit.sign_order(db, dict(book='ledger', order='m', items=[1], kg=1))

    def test_default_plan_is_stable_and_explains_rights(self):
        self.play('r2d', clear_b=True, litres=3, evaporation=0)
        self.open('r2d', ROUND2_ITEMS)
        drafts = [dict(order='w', items=[0], kg=1), dict(order='m', items=[1], kg=1)]
        with storage.connect(self.path, readonly=True) as db:
            answer = wind_credit.query_book(db, dict(book='ledger', drafts=drafts))
        # 两种安排都合法：每张单队单独都有 1 kg 复算成效，但两张一起超过全体
        # 成效，故默认撤回单队、改出联名单。
        self.assertEqual(answer['default']['kind'], 'joint')
        self.assertEqual(answer['default']['joint'],
                         dict(items=[0, 1], teams=['water', 'moist'], kg=1))
        self.assertEqual({d['order'] for d in answer['drafts']}, {'w', 'm'})
        self.assertTrue(all(d['credit_kg'] == 1 for d in answer['drafts']))
        self.assertTrue(all(d['violating_subset'] is None for d in answer['drafts']))
        # 稳定性：调换申请顺序，默认结果不变。
        with storage.connect(self.path, readonly=True) as db:
            swapped = wind_credit.query_book(db, dict(book='ledger', drafts=list(reversed(drafts))))
        self.assertEqual(swapped['default'], answer['default'])
        # 空账上先签一张单队单后，默认转为无可签空间而不是再发联名单。
        with storage.connect(self.path) as db:
            wind_credit.sign_order(db, dict(book='ledger', order='w', items=[0], kg=1))
        with storage.connect(self.path, readonly=True) as db:
            after = wind_credit.query_book(db, dict(book='ledger', drafts=drafts))
        self.assertEqual(after['default']['kind'], 'none')

    def test_default_plan_signs_independent_solos_when_they_do_not_overlap(self):
        # 单草稿且自身复算成效足额时，默认直接走单队单，不凭空造联名单。
        self.play('r2e', clear_b=True, litres=3, evaporation=0)
        self.open('r2e', ROUND2_ITEMS)
        with storage.connect(self.path, readonly=True) as db:
            answer = wind_credit.query_book(
                db, dict(book='ledger', drafts=[dict(order='w', items=[0], kg=1)]))
        self.assertEqual(answer['default']['kind'], 'solo')
        self.assertEqual(answer['default']['solo_orders'], ['w'])
        self.assertIsNone(answer['default']['joint'])
        self.assertTrue(answer['drafts'][0]['feasible'])

    def test_replay_does_not_touch_actual_ledger_and_audit_still_passes(self):
        self.play('r2f', clear_b=True, litres=3, evaporation=0)
        before = self.snapshot()
        self.open('r2f', ROUND2_ITEMS)
        with storage.connect(self.path) as db:
            wind_credit.query_book(db, dict(book='ledger', drafts=[]))
            wind_credit.sign_order(db, dict(book='ledger', order='j', items=[0, 1], kg=1))
            wind_credit.redeem_order(db, dict(book='ledger', order='j', teams=['water', 'moist']))
        self.assertEqual(self.snapshot(), before)
        with storage.connect(self.path, readonly=True) as db:
            report = audit.run(db, 'r2f')
        self.assertTrue(report['ok'])
        self.assertTrue(all(row['difference'] == 0 for row in report['balances'].values()))

    def snapshot(self):
        tables = ('events', *storage.ENTITIES, 'batches',
                  'profile_entries', 'drift_entries', 'roots_entries')
        with storage.connect(self.path, readonly=True) as db:
            db.execute('BEGIN')
            result = {
                table: [dict(r) for r in db.execute(f'SELECT * FROM {table} ORDER BY rowid')]
                for table in tables
            }
            db.rollback()
            return result

    def test_book_identity_and_registration_guardrails(self):
        self.play('r2g', clear_b=True, litres=3, evaporation=0)
        self.open('r2g', ROUND2_ITEMS)
        with storage.connect(self.path) as db:
            # 同场景/区间/岸段只能有一份功簿：换单号也不行。
            with self.assertRaisesRegex(InputError, 'CREDIT_BOOK_CONFLICT'):
                wind_credit.open_book(db, book_payload('other', 'r2g', ROUND2_ITEMS))
            # 同单号重报不同登记也不行。
            changed = book_payload('ledger', 'r2g', [ROUND2_ITEMS[0]])
            with self.assertRaisesRegex(InputError, 'CREDIT_BOOK_CONFLICT'):
                wind_credit.open_book(db, changed)
            # 原样重报幂等。
            again = wind_credit.open_book(db, book_payload('ledger', 'r2g', ROUND2_ITEMS))
            self.assertEqual(len(again['items']), 2)
        # 同一报文字段只能归一项作业。
        dup = [ROUND2_ITEMS[0], dict(team='other', tick=1, segment='B',
                                     field='litres', actual=3, replacement=1)]
        with storage.connect(self.path) as db:
            with self.assertRaisesRegex(InputError, 'DUPLICATE_KEY'):
                wind_credit.open_book(db, book_payload('dup', 'r2g', dup))
        # 实账值对不上拒绝开簿（换一段区间以绕开同键功簿冲突，单独验证实账核对）。
        wrong = [dict(team='water', tick=2, segment='B', field='litres', actual=2, replacement=0)]
        with storage.connect(self.path) as db:
            with self.assertRaisesRegex(InputError, 'CREDIT_INPUT_MISMATCH'):
                wind_credit.open_book(
                    db, dict(book='wrong', scene='r2g', first_tick=2, last_tick=2,
                             segment='B', items=wrong))
        # 场景不存在不能开功簿。
        with storage.connect(self.path) as db:
            with self.assertRaisesRegex(InputError, 'UNKNOWN_SCENE'):
                wind_credit.open_book(db, book_payload('x', 'missing', ROUND2_ITEMS))
        # 非联合模式场景不能开护砂功簿。
        from tidalridge import coast
        with storage.connect(self.path) as db:
            coast.submit(db, 'load', dict(
                scene='profile-only', event='start', rules=1, mode='profile',
                expected_revision=0,
                segments={s: dict(lower_f=0, lower_c=0, upper_f=0, upper_c=0,
                                  target=1, cliff_gap=1) for s in 'AB'}))
            with self.assertRaisesRegex(InputError, 'COMMAND_CONFLICT'):
                wind_credit.open_book(db, book_payload('p', 'profile-only', ROUND2_ITEMS))

    def test_input_guardrails(self):
        self.play('r2h', clear_b=True, litres=3, evaporation=0)
        bad_books = [
            dict(book='b', scene='r2h', first_tick=2, last_tick=1, segment='B', items=ROUND2_ITEMS),
            dict(book='b', scene='r2h', first_tick=1, last_tick=2, segment='C', items=ROUND2_ITEMS),
            dict(book='b', scene='r2h', first_tick=1, last_tick=2, segment='B', items=[]),
            dict(book='b', scene='r2h', first_tick=1, last_tick=2, segment='B',
                 items=ROUND2_ITEMS + [dict(team='x', tick=1, segment='B',
                                            field='litres', actual=3, replacement=0)] * 5),
            dict(book='b', scene='r2h', first_tick=1, last_tick=2, segment='B',
                 items=[dict(team='x', tick=1, segment='B', field='wave', actual=0, replacement=0)]),
            dict(book='b', scene='r2h', first_tick=1, last_tick=2, segment='B',
                 items=[dict(team='x', tick=1, segment='B', field='clear', actual=1, replacement=0)]),
        ]
        with storage.connect(self.path) as db:
            for payload in bad_books:
                with self.subTest(payload=payload):
                    with self.assertRaises(InputError):
                        wind_credit.open_book(db, payload)
            self.open('r2h', ROUND2_ITEMS, book='b')
            for payload in (
                dict(book='b', order='o', items=[9], kg=1),
                dict(book='b', order='o', items=[0, 0], kg=1),
                dict(book='b', order='o', items=[0], kg=0),
            ):
                with self.subTest(payload=payload):
                    with self.assertRaises(InputError):
                        wind_credit.sign_order(db, payload)
            with self.assertRaisesRegex(InputError, 'UNKNOWN_CREDIT'):
                wind_credit.show_book(db, 'nope')

    def test_query_is_advisory_and_sign_rechecks_current_orders(self):
        self.play('r2i', clear_b=True, litres=3, evaporation=0)
        self.open('r2i', ROUND2_ITEMS)
        with storage.connect(self.path, readonly=True) as db:
            answer = wind_credit.query_book(
                db, dict(book='ledger', drafts=[dict(order='w', items=[0], kg=1)]))
            self.assertTrue(answer['drafts'][0]['feasible'])
            self.assertEqual(answer['signed_orders'], [])
        # 查询不改库。
        with storage.connect(self.path, readonly=True) as db:
            self.assertEqual(wind_credit.show_book(db, 'ledger')['orders'], [])
        # 正式签发时再次核对：先由另一连接占掉额度，签发即失败。
        with storage.connect(self.path) as db:
            wind_credit.sign_order(db, dict(book='ledger', order='m-first', items=[1], kg=1))
        with storage.connect(self.path) as db:
            with self.assertRaisesRegex(InputError, 'CREDIT_EXCEEDED'):
                wind_credit.sign_order(db, dict(book='ledger', order='w-late', items=[0], kg=1))


    def test_replay_includes_nourishment_batches_and_keeps_audit_clean(self):
        from tidalridge import coast
        with storage.connect(self.path) as db:
            coast.submit(db, 'load', load_input('batch-scene'))
            first = dict(scene='batch-scene', event='b1', tick=1, expected_revision=1,
                         wave=dict(A=4, B=0),
                         batches=[dict(batch='n1', segment='A', f=3, c=1)],
                         speed=4, direction='AB', clear=dict(A=False, B=True),
                         irrigation=dict(A=dict(litres=0, grams_per_litre=0, evaporation=0),
                                         B=dict(litres=3, grams_per_litre=0, evaporation=0)))
            coast.submit(db, 'step', first)
            coast.submit(db, 'step', beat('batch-scene', 2, 2, speed=1))
            view = wind_credit.open_book(db, dict(
                book='bk', scene='batch-scene', first_tick=1, last_tick=2, segment='B',
                items=ROUND2_ITEMS))
            self.assertEqual(len(view['replays']), 4)
            report = audit.run(db, 'batch-scene')
            self.assertTrue(report['ok'])
            self.assertTrue(all(row['difference'] == 0 for row in report['balances'].values()))

    def test_clearance_haul_enters_sand_ledger_but_not_credit(self):
        self.play('haul', clear_b=True, litres=3, evaporation=0)
        with storage.connect(self.path) as db:
            # 实绩中清障外运以 haul 入账。
            haul = db.execute(
                "SELECT COALESCE(SUM(amount),0) FROM drift_entries WHERE scene='haul' "
                "AND kind='clearance' AND destination='haul'").fetchone()[0]
            self.assertEqual(haul, 4)
            view = wind_credit.open_book(db, dict(
                book='hb', scene='haul', first_tick=1, last_tick=2, segment='B',
                items=[ROUND2_ITEMS[0]]))
            # 功量只来自场外风损，haul 不出现于风损序列。
            self.assertTrue(all(
                loss['wind_loss'] >= 0 for r in view['replays'] for loss in r['ticks']))

    def test_six_items_sixty_four_masks_and_seventh_rejected(self):
        self.play('six', clear_b=True, litres=3, evaporation=0)
        items = [
            dict(team='t1', tick=1, segment='B', field='litres', actual=3, replacement=0),
            dict(team='t2', tick=1, segment='B', field='evaporation', actual=0, replacement=3),
            dict(team='t3', tick=1, segment='B', field='clear', actual=True, replacement=False),
            dict(team='t4', tick=1, segment='A', field='litres', actual=0, replacement=1),
            dict(team='t5', tick=2, segment='B', field='litres', actual=0, replacement=1),
            dict(team='t6', tick=2, segment='A', field='clear', actual=False, replacement=True),
        ]
        view = self.open('six', items)
        self.assertEqual(len(view['replays']), 64)
        self.assertTrue(all(r['credit_kg'] >= 0 for r in view['replays']))
        with storage.connect(self.path) as db:
            with self.assertRaisesRegex(InputError, 'INVALID_ITEMS'):
                wind_credit.open_book(db, dict(
                    book='seven', scene='six', first_tick=1, last_tick=2, segment='A',
                    items=items + [dict(team='t7', tick=2, segment='B',
                                        field='evaporation', actual=0, replacement=1)]))


class CreditCli(unittest.TestCase):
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
            cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True)
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        return json.loads(result.stdout)

    def send(self, command, payload, code=0):
        self.input.write_text(json.dumps(payload))
        return self.cli(command, '--input', str(self.input), code=code)

    def test_full_round_trips_through_cli_across_reopen(self):
        self.send('load', load_input('cli-r2'))
        self.send('step', beat('cli-r2', 1, 1, clear_b=True, litres=3, evaporation=0))
        self.send('step', beat('cli-r2', 2, 2, speed=1))
        self.send('credit-open', book_payload('cli-book', 'cli-r2', ROUND2_ITEMS))
        self.send('credit-sign', dict(book='cli-book', order='w', items=[0], kg=1))
        self.send('credit-redeem', dict(book='cli-book', order='w', teams=['water']))
        # 关库重开后第二队申请被拒，原单与核销状态可查。
        rejected = self.send('credit-sign',
                             dict(book='cli-book', order='m', items=[1], kg=1), code=2)
        self.assertEqual(rejected['error'], 'CREDIT_EXCEEDED')
        shown = self.cli('credit-show', '--book', 'cli-book')
        self.assertEqual(shown['orders'][0],
                         dict(order='w', mask=1, kg=1, teams=['water'], signed=1, redeemed=1))
        # 只读查询在只读连接上工作。
        answer = self.send('credit-query',
                           dict(book='cli-book', drafts=[dict(order='m', items=[1], kg=1)]))
        self.assertFalse(answer['drafts'][0]['feasible'])
        # 重放复算的各拍风损与可签公斤数可对平。
        replays = {r['mask']: r for r in shown['replays']}
        self.assertEqual([t['wind_loss'] for t in replays[0]['ticks']], [1, 1])
        self.assertEqual(replays[3]['credit_kg'], 1)


if __name__ == '__main__':
    unittest.main()
