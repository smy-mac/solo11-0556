from .input import ENDS


def deposit(state, incoming, erosion, clear, record):
    for segment in ENDS:
        row = state[segment]
        if clear[segment]:
            record('drift', segment, 'clearance', 'F', row['fence'], f'{segment}.fence', 'haul')
            row['fence'] = 0
        caught = min(incoming[segment], row['fence_capacity'] - row['fence'])
        passed = incoming[segment] - caught
        row['fence'] += caught
        row['dune'] += passed
        row['bed_delta'] = passed - erosion[segment]
        record('drift', segment, 'capture', 'F', caught, f'{segment}.air', f'{segment}.fence')
        record('drift', segment, 'bypass', 'F', passed, f'{segment}.air', f'{segment}.D')
        record('drift', segment, 'bed_delta', 'F', row['bed_delta'], f'{segment}.D', f'{segment}.D')
