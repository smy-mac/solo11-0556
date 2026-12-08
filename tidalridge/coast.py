import json

from . import barrier, drift, profile, repair, roots, storage
from .input import ENDS, canonical, identifier, require, validate


def initialize(db, data):
    scene = data['scene']
    require(storage.event_at(db, scene) is None, 'SCENE_EXISTS')
    storage.insert(db, 'scenes', scene=scene, mode=data['mode'], rules=data['rules'])
    state = data['segments']
    for segment, row in state.items():
        config = {k: row[k] for k in ('target', 'cliff_gap', 'fence_capacity', 'water_capacity') if k in row}
        storage.insert(db, 'config', scene=scene, segment=segment, **config)
    state = {segment: dict(row) for segment, row in state.items()}
    for row in state.values():
        if 'target' in row:
            row['cliff'] = 'CUT' if repair.gap(row) >= row['cliff_gap'] else 'STABLE'
        if 'dune' in row:
            row['bed_delta'] = 0
        if 'cover' in row:
            row.update(vegetation='HEALTHY' if row['cover'] else 'DORMANT', reasons=[],
                       recovered=False, root_bed_delta=0)
    return state


def advance(db, command, data, state, revision, fault, balance=None):
    scene = data['scene']
    sequence = 0

    def record(subsystem, segment, kind, material, amount, source, destination):
        nonlocal sequence
        sequence += 1
        storage.insert(db, f'{subsystem}_entries', scene=scene, revision=revision,
                       sequence=sequence, segment=segment, kind=kind, material=material,
                       amount=amount, source=source, destination=destination)

    plan = None
    if command == 'step' and balance is not None:
        plan = roots.plan(state, data['wave'], data['watering'], data.get('prefer', 'water'), balance)
        for segment in ENDS:
            choice = plan[segment]
            storage.insert(db, 'watering', scene=scene, revision=revision, segment=segment,
                           litres=choice['litres'], window=choice['window'])
        balance['water'] -= sum(choice['litres'] for choice in plan.values())
        balance['quota'] -= sum(choice['drained_salt'] for choice in plan.values())
    if command in ('profile', 'step'):
        profile.erode(state, data['wave'], record)
        repair.update_cliffs(state)
        for index, result in enumerate(repair.apply_batches(state, data['batches'], record), 1):
            storage.insert(db, 'batches', scene=scene, revision=revision, sequence=index, **result)
    if command in ('drift', 'step'):
        cover = {segment: state[segment]['cover'] for segment in ENDS} if command == 'step' else data['cover_before']
        incoming, erosion = drift.mobilize(state, data['speed'], data['direction'], cover, record)
        barrier.deposit(state, incoming, erosion, data['clear'], record)
        if fault is not None:
            fault('after_drift')
    if command in ('roots', 'step'):
        for segment in ENDS:
            row = state[segment]
            delta = row['bed_delta'] if command == 'step' else data['bed_delta'][segment]
            if plan is not None:
                choice = plan[segment]
                roots.advance_staged(row, segment, data['wave'][segment], choice['litres'], choice['window'],
                                     data['watering'][segment]['evaporation'], delta, record)
            else:
                roots.advance(row, segment, data['wave'][segment], data['irrigation'][segment], delta, record)


def submit(db, command, data, fault=None):
    require(command in ('load', 'profile', 'drift', 'roots', 'step'), 'COMMAND_CONFLICT')
    require(type(data) is dict, 'INVALID_OBJECT')
    identifier(data.get('scene'))
    identifier(data.get('event'))
    scene, event = data['scene'], data['event']
    request = canonical(data)
    with storage.writing(db):
        old = db.execute('SELECT * FROM events WHERE scene=? AND event=?', (scene, event)).fetchone()
        if old is not None:
            require(old['command'] == command and old['request'] == request, 'EVENT_CONFLICT')
            return json.loads(old['receipt'])
        balance = None
        if command == 'load':
            validate(command, data)
            state = initialize(db, data)
            revision, tick = 1, 0
            if 'bucket' in data:
                balance = dict(data['bucket'])
        else:
            old = storage.event_at(db, scene)
            require(old is not None, 'UNKNOWN_SCENE')
            mode = db.execute('SELECT mode FROM scenes WHERE scene=?', (scene,)).fetchone()[0]
            require(command == ('step' if mode == 'joint' else mode), 'COMMAND_CONFLICT')
            balance = storage.balance_at(db, scene, old['revision'])
            validate(command, data, bucket=balance is not None)
            tick = data['tick']
            require(tick == old['tick'] + 1, 'TICK_CONFLICT')
            require(data['expected_revision'] == old['revision'], 'VERSION_CONFLICT')
            ids = [batch['batch'] for batch in data.get('batches', [])]
            require(len(ids) == len(set(ids)), 'BATCH_CONFLICT')
            for batch_id in ids:
                require(db.execute('SELECT 1 FROM batches WHERE scene=? AND batch=?',
                                   (scene, batch_id)).fetchone() is None, 'BATCH_CONFLICT')
            revision = old['revision'] + 1
            state = storage.snapshot(db, scene, old['revision'])
        storage.insert(db, 'events', scene=scene, revision=revision, tick=tick, event=event,
                       command=command, request=request)
        if command != 'load':
            advance(db, command, data, state, revision, fault, balance)
        storage.persist(db, scene, revision, state)
        if balance is not None:
            storage.insert(db, 'balances', scene=scene, revision=revision, **balance)
        receipt = storage.show(db, scene, revision)
        db.execute('UPDATE events SET receipt=? WHERE scene=? AND revision=?',
                   (canonical(receipt), scene, revision))
        return receipt
