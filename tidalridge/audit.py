import json
import sqlite3
from contextlib import closing
from fractions import Fraction

from . import coast, handover, storage
from .input import require

TABLES = ('config', *storage.ENTITIES, 'batches', 'profile_entries', 'drift_entries', 'roots_entries')
SAND = {'F': ('lower_f', 'upper_f', 'dune', 'fence'), 'C': ('lower_c', 'upper_c')}


def numeric(value):
    """分录与快照里的量：整数保留，最简分数字符串还原成有理数。"""
    if isinstance(value, str):
        return Fraction(value)
    return value


def display(value):
    return str(value) if isinstance(value, Fraction) else value


def balances(initial, current, entries):
    result = {}
    # Entries read straight from the store still carry the split
    # amount/amount_text columns; fold them into one exact numeric amount.
    entries = [dict(entry, amount=numeric(entry['amount'])) for entry in entries]
    for grain, keys in SAND.items():
        if not any(key in row for row in initial.values() for key in keys):
            continue
        start = sum(row.get(key, 0) for row in initial.values() for key in keys)
        remaining = sum(row.get(key, 0) for row in current.values() for key in keys)
        amounts = [e for e in entries if e['material'] == grain]
        incoming = sum(e['amount'] for e in amounts if e['kind'] == 'nourishment')
        losses = {dest: sum(e['amount'] for e in amounts if e['destination'] == dest)
                  for dest in ('sea', 'wind_loss', 'haul')}
        result[grain] = dict(initial=start, incoming=incoming, remaining=remaining, **losses,
                             difference=start + incoming - remaining - sum(losses.values()))
    for segment, row in current.items():
        for key, material in (('water', 'W'), ('salt', 'S')):
            if key not in row:
                continue
            root = f'{segment}.root'
            amounts = [e for e in entries if e['segment'] == segment and e['material'] == material]
            incoming = sum(numeric(e['amount']) for e in amounts if e['destination'] == root)
            outgoing = sum(numeric(e['amount']) for e in amounts if e['source'] == root)
            start, remaining = numeric(initial[segment][key]), numeric(row[key])
            result[f'{segment}.{key}'] = dict(initial=display(start), incoming=display(incoming),
                                              outgoing=display(outgoing), remaining=display(remaining),
                                              difference=display(start + incoming - outgoing - remaining))
    return result


def difference(expected, actual):
    if type(expected) is type(actual) is dict:
        for key in sorted(expected.keys() | actual.keys()):
            if key not in expected or key not in actual or expected[key] != actual[key]:
                return {'field': key, **difference(expected.get(key), actual.get(key))}
    if type(expected) is type(actual) is list:
        for i, (left, right) in enumerate(zip(expected, actual)):
            if left != right:
                return {'index': i, **difference(left, right)}
        return {'expected_count': len(expected), 'actual_count': len(actual)}
    result = {'expected': expected, 'actual': actual}
    if type(expected) is type(actual) is int:
        result['delta'] = actual - expected
    return result


def check_handovers(db, scene):
    """用同一份 roots 实账复算已签交班单：链序、三笔累计约束与回执一致性。"""
    headers = db.execute('SELECT * FROM handover_headers WHERE scene=? ORDER BY first_tick', (scene,)).fetchall()
    if not headers:
        return None
    last_tick = headers[-1]['last_tick']
    actuals = handover.drain_ledger(db, scene, last_tick)
    expected_first = 1
    signed = {}
    for header in headers:
        if header['first_tick'] != expected_first:
            return dict(ok=False, scene=scene, revision=header['first_tick'], entity='handover_headers',
                        difference={'field': 'first_tick', 'expected': expected_first,
                                    'actual': header['first_tick']})
        try:
            receipt = json.loads(header['receipt'])
        except ValueError:
            return dict(ok=False, scene=scene, revision=header['first_tick'], entity='handover_headers',
                        difference={'field': 'receipt', 'error': 'INVALID_RECEIPT'})
        lines = db.execute('SELECT * FROM handover_lines WHERE scene=? AND sheet=? ORDER BY tick, segment',
                           (scene, header['sheet'])).fetchall()
        if len(lines) != 2 * (header['last_tick'] - header['first_tick'] + 1):
            return dict(ok=False, scene=scene, revision=header['last_tick'], entity='handover_lines',
                        difference={'field': 'line_count', 'expected': 2 * (header['last_tick'] - header['first_tick'] + 1),
                                    'actual': len(lines)})
        receipt_grams = {(line['tick'], segment): line[segment]['grams'] for line in receipt['lines']
                         for segment in ('A', 'B')}
        for line in lines:
            key = (line['tick'], line['segment'])
            if key not in receipt_grams or receipt_grams[key] != line['grams']:
                return dict(ok=False, scene=scene, revision=line['tick'], entity='handover_lines',
                            difference={'field': 'grams', 'tick': line['tick'], 'segment': line['segment'],
                                        'expected': receipt_grams.get(key), 'actual': line['grams']})
            if line['drained'] != str(actuals[line['tick']][line['segment']]):
                return dict(ok=False, scene=scene, revision=line['tick'], entity='handover_lines',
                            difference={'field': 'drained', 'tick': line['tick'],
                                        'segment': line['segment'],
                                        'expected': str(actuals[line['tick']][line['segment']]),
                                        'actual': line['drained']})
            signed.setdefault(line['tick'], {})[line['segment']] = line['grams']
        expected_first = header['last_tick'] + 1
    # 已签前缀逐拍三约束（与办理时同一套规则），任何篡改都会在此显形。
    prefix_ticks = set(signed)
    if prefix_ticks != set(range(1, last_tick + 1)):
        return dict(ok=False, scene=scene, revision=last_tick, entity='handover_lines',
                    difference={'field': 'coverage', 'expected': list(range(1, last_tick + 1)),
                                'actual': sorted(prefix_ticks)})
    if not handover.verify_prefix(actuals, signed, last_tick + 1):
        return dict(ok=False, scene=scene, revision=last_tick, entity='handover_lines',
                    difference={'field': 'constraints', 'detail': 'floor_ceil_or_cumulative_mismatch'})
    return None


def run(db, scene):
    db.execute('BEGIN')
    try:
        return replay(db, scene)
    finally:
        db.rollback()


def replay(db, scene):
    descriptor = db.execute('SELECT * FROM scenes WHERE scene=?', (scene,)).fetchone()
    require(descriptor is not None, 'UNKNOWN_SCENE')
    events = db.execute('SELECT * FROM events WHERE scene=? ORDER BY revision', (scene,)).fetchall()
    if not events:
        return dict(ok=False, scene=scene, revision=1, entity='events', difference={'missing': 1})
    entries = []
    with closing(sqlite3.connect(':memory:', isolation_level=None)) as copy:
        copy.row_factory = sqlite3.Row
        copy.execute('PRAGMA foreign_keys=ON')
        storage.init(copy)
        for revision, event in enumerate(events, 1):
            def mismatch(entity, detail):
                return dict(ok=False, scene=scene, revision=revision, entity=entity, difference=detail)

            try:
                request = json.loads(event['request'])
                if request['scene'] != scene:
                    return mismatch('events', difference(scene, request['scene']))
                rebuilt = coast.submit(copy, event['command'], request)
            except (ValueError, KeyError, TypeError, sqlite3.Error) as exc:
                return mismatch('events', {'error': str(exc)})
            copy_event = storage.event_at(copy, scene, revision)
            if copy_event is None or event['receipt'] is None:
                return mismatch('events', {'error': 'missing replay event or receipt'})
            for key in ('revision', 'tick', 'event', 'command', 'request'):
                if event[key] != copy_event[key]:
                    return mismatch('events', {'field': key, **difference(copy_event[key], event[key])})
            if revision == 1:
                expected = dict(copy.execute('SELECT * FROM scenes WHERE scene=?', (scene,)).fetchone())
                if expected != dict(descriptor):
                    return mismatch('scenes', difference(expected, dict(descriptor)))
            for table in TABLES:
                expected = storage.rows_at(copy, table, scene, revision)
                actual = storage.rows_at(db, table, scene, revision)
                if expected != actual:
                    return mismatch(table, difference(expected, actual))
            if copy_event['receipt'] != event['receipt']:
                try:
                    actual = json.loads(event['receipt'])
                except ValueError:
                    actual = event['receipt']
                return mismatch('receipt', difference(rebuilt, actual))
            actual = storage.show(db, scene, revision)
            if actual != rebuilt:
                return mismatch('snapshot', difference(rebuilt, actual))
            current = actual['segments']
            if revision == 1:
                initial = current
            entries.extend(actual['entries'])
            totals = balances(initial, current, entries)
            for entity, ledger in totals.items():
                if ledger['difference'] != 0 and ledger['difference'] != '0':
                    return mismatch(entity, ledger)
    handover_fault = check_handovers(db, scene)
    if handover_fault is not None:
        return handover_fault
    return dict(ok=True, scene=scene, revisions=len(events), balances=totals)
