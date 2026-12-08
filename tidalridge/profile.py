from .input import ENDS, InputError


def erode(state, wave, record):
    for segment in ENDS:
        row = state[segment]
        fine = min(row['lower_f'], wave[segment])
        coarse = min(row['lower_c'], wave[segment] // 2)
        row['lower_f'] -= fine
        row['lower_c'] -= coarse
        row['upper_c'] += coarse
        direct = fine // 2
        record('profile', segment, 'wave_direct', 'F', direct, f'{segment}.L', 'sea')
        destination = 'B.L' if segment == 'A' else 'sea'
        record('profile', segment, 'wave_alongshore', 'F', fine - direct, f'{segment}.L', destination)
        record('profile', segment, 'wave_sort', 'C', coarse, f'{segment}.L', f'{segment}.U')
        if segment == 'A':
            exchange = fine - direct
    state['B']['lower_f'] += exchange


def diversion_problem(state, wave, gates, outfalls, diversion):
    for segment in ENDS:
        other = 'B' if segment == 'A' else 'A'
        sent = diversion[segment + other] + diversion['sea_' + segment]
        if diversion[segment + other] > gates[segment + other]:
            return 'INFEASIBLE_DIVERSION'
        if diversion['sea_' + segment] > outfalls[segment]:
            return 'INFEASIBLE_DIVERSION'
        if sent > wave[segment] or sent > state[segment]['lower_f']:
            return 'INFEASIBLE_DIVERSION'
    for segment in ENDS:
        other = 'B' if segment == 'A' else 'A'
        received = diversion[other + segment]
        sent = diversion[segment + other] + diversion['sea_' + segment]
        if not 0 <= state[segment]['lower_f'] - sent + received <= state[segment]['lower_f_capacity']:
            return 'INFEASIBLE_DIVERSION'
    return None


def swap(state, wave, gates, outfalls, diversion, record):
    problem = diversion_problem(state, wave, gates, outfalls, diversion)
    if problem is not None:
        raise InputError(problem)
    for segment in ENDS:
        other = 'B' if segment == 'A' else 'A'
        row = state[segment]
        alongshore = diversion[segment + other]
        sea = diversion['sea_' + segment]
        coarse = min(row['lower_c'], (alongshore + sea) // 2)
        row['lower_f'] -= alongshore + sea
        row['lower_c'] -= coarse
        row['upper_c'] += coarse
        record('profile', segment, 'exchange', 'F', alongshore, f'{segment}.L', f'{other}.L')
        record('profile', segment, 'outfall', 'F', sea, f'{segment}.L', 'sea')
        record('profile', segment, 'wave_sort', 'C', coarse, f'{segment}.L', f'{segment}.U')
    for segment in ENDS:
        other = 'B' if segment == 'A' else 'A'
        state[other]['lower_f'] += diversion[segment + other]
