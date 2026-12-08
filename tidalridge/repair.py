

def gap(row):
    return max(0, row['target'] - row['lower_f'] - row['lower_c'])


def update_cliffs(state):
    for row in state.values():
        if row['cliff'] == 'CUT':
            if gap(row) == 0:
                row['cliff'] = 'RESTORED'
        elif gap(row) >= row['cliff_gap']:
            row['cliff'] = 'CUT'


def apply_batches(state, batches, record):
    for batch in batches:
        segment = batch['segment']
        row = state[segment]
        fine, coarse = batch['f'], batch['c']
        before, cliff = gap(row), row['cliff']
        capacity = row.get('lower_f_capacity')
        reason = None
        if cliff != 'CUT':
            reason = 'NO_CUT'
        elif fine + coarse == 0:
            reason = 'NONPOSITIVE'
        elif fine + coarse > before:
            reason = 'EXCEEDS_GAP'
        elif not coarse <= fine <= 3 * coarse:
            reason = 'BAD_MIX'
        elif capacity is not None and row['lower_f'] + fine > capacity:
            reason = 'EXCEEDS_CAPACITY'
        else:
            row['lower_f'] += fine
            row['lower_c'] += coarse
            record('profile', segment, 'nourishment', 'F', fine, batch['batch'], f'{segment}.L')
            record('profile', segment, 'nourishment', 'C', coarse, batch['batch'], f'{segment}.L')
            if gap(row) == 0:
                row['cliff'] = 'RESTORED'
        yield dict(batch, reason=reason, gap_before=before, gap_after=gap(row),
                   cliff_before=cliff, cliff_after=row['cliff'])
