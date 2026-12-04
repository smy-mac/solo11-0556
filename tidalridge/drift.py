from .input import ENDS


def mobilize(state, speed, direction, cover, record):
    upstream, downstream = direction
    incoming, erosion = dict.fromkeys(ENDS, 0), {}
    for segment in ENDS:
        row = state[segment]
        budget = max(0, speed - cover[segment])
        upper, dune = min(row['upper_f'], budget), min(row['dune'], budget)
        row['upper_f'] -= upper
        row['dune'] -= dune
        erosion[segment] = dune
        destination = 'wind_loss'
        if segment == upstream:
            destination = f'{downstream}.air'
            incoming[downstream] = upper + dune
        record('drift', segment, 'wind_upper', 'F', upper, f'{segment}.U', destination)
        record('drift', segment, 'wind_dune', 'F', dune, f'{segment}.D', destination)
    return incoming, erosion
