from .input import ENDS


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
