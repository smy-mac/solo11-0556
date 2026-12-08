from . import profile, repair, storage
from .input import ENDS, require, validate_order


def key(state):
    return tuple((segment, state[segment]['lower_f'], state[segment]['lower_c'],
                  state[segment]['upper_c'], state[segment]['cliff']) for segment in ENDS)


def preference(diversion):
    return (sum(diversion.values()), diversion['sea_A'] + diversion['sea_B'],
            diversion['AB'], diversion['BA'], diversion['sea_A'], diversion['sea_B'])


def candidates(state, tick):
    wave, gates, outfalls = tick['wave'], tick['gates'], tick['outfalls']
    fine = {segment: state[segment]['lower_f'] for segment in ENDS}
    found = []
    for ab in range(min(gates['AB'], wave['A'], fine['A']) + 1):
        for sea_a in range(min(outfalls['A'], wave['A'] - ab, fine['A'] - ab) + 1):
            for ba in range(min(gates['BA'], wave['B'], fine['B']) + 1):
                for sea_b in range(min(outfalls['B'], wave['B'] - ba, fine['B'] - ba) + 1):
                    diversion = dict(AB=ab, BA=ba, sea_A=sea_a, sea_B=sea_b)
                    if profile.diversion_problem(state, wave, gates, outfalls, diversion) is None:
                        found.append(diversion)
    return sorted(found, key=preference)


def settle(state, tick, diversion):
    new = {segment: dict(row) for segment, row in state.items()}
    entries = []

    def record(subsystem, segment, kind, material, amount, source, destination):
        entries.append(dict(subsystem=subsystem, sequence=len(entries) + 1, segment=segment,
                            kind=kind, material=material, amount=amount,
                            source=source, destination=destination))

    profile.swap(new, tick['wave'], tick['gates'], tick['outfalls'], diversion, record)
    repair.update_cliffs(new)
    batches = list(repair.apply_batches(new, tick['batches'], record))
    for row in new.values():
        if 'target' in row:
            row['gap'] = repair.gap(row)
    return new, entries, batches


def search(state, ticks, required, dead, index=0):
    if index == len(ticks):
        return [] if all(state[segment]['cliff'] == 'RESTORED' for segment in required['restored']) else None
    marker = (index, key(state))
    if marker in dead:
        return None
    for diversion in candidates(state, ticks[index]):
        new, entries, batches = settle(state, ticks[index], diversion)
        if any(batch['batch'] in required['batches'] and batch['reason'] is not None for batch in batches):
            continue
        rest = search(new, ticks, required, dead, index + 1)
        if rest is not None:
            return [(diversion, entries, batches, new)] + rest
    dead.add(marker)
    return None


def run(db, data):
    validate_order(data)
    scene = data['scene']
    require(db.execute('SELECT 1 FROM scenes WHERE scene=?', (scene,)).fetchone() is not None, 'UNKNOWN_SCENE')
    require(storage.lesson(db, scene), 'COMMAND_CONFLICT')
    event = storage.event_at(db, scene)
    state = storage.snapshot(db, scene, event['revision'])
    required = dict(batches=set(data['require']['batches']), restored=data['require']['restored'])
    solution = search(state, data['ticks'], required, set())
    if solution is None:
        return dict(scene=scene, ok=False, reason='INFEASIBLE_PLAN', revision=event['revision'])
    ticks = []
    for index, (diversion, entries, batches, new) in enumerate(solution, 1):
        spec = data['ticks'][index - 1]
        tick = event['tick'] + index
        suggestion = dict(scene=scene, event=f'plan-{tick}', tick=tick,
                          expected_revision=event['revision'] + index - 1,
                          wave=spec['wave'], gates=spec['gates'], outfalls=spec['outfalls'],
                          diversion=diversion, batches=spec['batches'])
        ticks.append(dict(tick=tick, diversion=diversion, entries=entries, batches=batches,
                          segments=new, input=suggestion))
    return dict(scene=scene, ok=True, revision=event['revision'], ticks=ticks)
