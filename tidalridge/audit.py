import json
import sqlite3
from contextlib import closing

from . import coast, storage
from .input import require

TABLES = ('config', *storage.ENTITIES, 'batches', 'profile_entries', 'drift_entries', 'roots_entries',
          'balances', 'watering')
SAND = {'F': ('lower_f', 'upper_f', 'dune', 'fence'), 'C': ('lower_c', 'upper_c')}


def balances(initial, current, entries):
    result = {}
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
            incoming = sum(e['amount'] for e in amounts if e['destination'] == root)
            outgoing = sum(e['amount'] for e in amounts if e['source'] == root)
            start, remaining = initial[segment][key], row[key]
            result[f'{segment}.{key}'] = dict(initial=start, incoming=incoming, outgoing=outgoing,
                                              remaining=remaining, difference=start + incoming - outgoing - remaining)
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
    initial_balance = None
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
                initial_balance = actual.get('balances')
            entries.extend(actual['entries'])
            totals = balances(initial, current, entries)
            if initial_balance is not None:
                drawn = sum(entry['amount'] for entry in entries if entry['kind'] == 'irrigation_water')
                drained = sum(entry['amount'] for entry in entries if entry['kind'] == 'drain_salt')
                now = actual['balances']
                totals['bucket'] = dict(initial=initial_balance['water'], outgoing=drawn,
                                        remaining=now['water'],
                                        difference=initial_balance['water'] - drawn - now['water'])
                totals['quota'] = dict(initial=initial_balance['quota'], outgoing=drained,
                                       remaining=now['quota'],
                                       difference=initial_balance['quota'] - drained - now['quota'])
            for entity, ledger in totals.items():
                if ledger['difference']:
                    return mismatch(entity, ledger)
    return dict(ok=True, scene=scene, revisions=len(events), balances=totals)
