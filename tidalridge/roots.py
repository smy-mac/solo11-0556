from fractions import Fraction

from .input import ENDS, require


def salinity(row):
    return str(Fraction(row['salt'], row['water'])) if row['water'] else None


def inflows(litres, window, wave):
    fresh = ('irrigation', litres, 0)
    surf = ('wave', wave, 2 * wave)
    if litres:
        return [surf, fresh] if window == 'post' else [fresh, surf]
    return [surf]


def pour(water, salt, capacity, added_water, added_salt):
    water += added_water
    salt += added_salt
    drainage = max(0, water - capacity)
    drained = salt * drainage // water if water else 0
    return water - drainage, salt - drained, drainage, drained


def settle(row, bed_delta, water, salt):
    reasons = [reason for reason, hit in (
        ('DRY', water < 2), ('SALTY', salt > water), ('BURIAL', bed_delta >= 2),
        ('EXPOSURE', bed_delta <= -2),
    ) if hit]
    cover = max(0, row['cover'] - 1) if reasons else min(3, row['cover'] + 1)
    previous = row['vegetation']
    vegetation = 'DORMANT' if cover == 0 else 'STRESSED' if reasons else 'HEALTHY'
    row.update(water=water, salt=salt, cover_before=row['cover'], cover=cover, vegetation=vegetation,
               previous=previous, reasons=reasons, recovered=vegetation == 'HEALTHY' and previous != 'HEALTHY',
               root_bed_delta=bed_delta)


def advance(row, segment, wave, irrigation, bed_delta, record):
    litres = irrigation['litres']
    salt = litres * irrigation['grams_per_litre']
    total_water = row['water'] + wave + litres
    total_salt = row['salt'] + 2 * wave + salt
    drainage = max(0, total_water - row['water_capacity'])
    drained_salt = total_salt * drainage // total_water if total_water else 0
    evaporation = min(irrigation['evaporation'], total_water - drainage)
    root = f'{segment}.root'
    for kind, material, amount, source, destination in (
        ('wave_water', 'W', wave, 'wave', root), ('wave_salt', 'S', 2 * wave, 'wave', root),
        ('irrigation_water', 'W', litres, 'irrigation', root), ('irrigation_salt', 'S', salt, 'irrigation', root),
        ('drain_water', 'W', drainage, root, 'drain'), ('drain_salt', 'S', drained_salt, root, 'drain'),
        ('evaporation', 'W', evaporation, root, 'air'),
    ):
        record('roots', segment, kind, material, amount, source, destination)
    settle(row, bed_delta, total_water - drainage - evaporation, total_salt - drained_salt)


def advance_staged(row, segment, wave, litres, window, evaporation, bed_delta, record):
    water, salt = row['water'], row['salt']
    root = f'{segment}.root'
    for source, added_water, added_salt in inflows(litres, window, wave):
        water, salt, drainage, drained = pour(water, salt, row['water_capacity'], added_water, added_salt)
        record('roots', segment, f'{source}_water', 'W', added_water, source, root)
        record('roots', segment, f'{source}_salt', 'S', added_salt, source, root)
        record('roots', segment, 'drain_water', 'W', drainage, root, 'drain')
        record('roots', segment, 'drain_salt', 'S', drained, root, 'drain')
    evaporation = min(evaporation, water)
    water -= evaporation
    record('roots', segment, 'evaporation', 'W', evaporation, root, 'air')
    settle(row, bed_delta, water, salt)


def outcome(row, wave, litres, window, evaporation):
    water, salt = row['water'], row['salt']
    drained_water = drained_salt = 0
    for _source, added_water, added_salt in inflows(litres, window, wave):
        water, salt, drainage, drained = pour(water, salt, row['water_capacity'], added_water, added_salt)
        drained_water += drainage
        drained_salt += drained
    water -= min(evaporation, water)
    return water, salt, drained_water, drained_salt


def plan(state, wave, orders, prefer, balance):
    choices = {}
    for segment in ENDS:
        order = orders[segment]
        row = state[segment]
        windows = ('pre', 'post') if order['window'] == 'any' else (order['window'],)
        options = []
        for litres in range(order['litres_min'], order['litres_max'] + 1):
            for window in (windows if litres else (None,)):
                water, salt, _drained_water, drained_salt = outcome(row, wave[segment], litres, window,
                                                                    order['evaporation'])
                if water >= order['min_water'] and salt <= order['max_salt']:
                    options.append(dict(litres=litres, window=window, salt=salt, drained_salt=drained_salt))
        choices[segment] = options
    rank = {None: 0, 'pre': 1, 'post': 2}
    best = None
    for first in choices['A']:
        for second in choices['B']:
            litres = first['litres'] + second['litres']
            drained = first['drained_salt'] + second['drained_salt']
            if litres > balance['water'] or drained > balance['quota']:
                continue
            key = (first['salt'] + second['salt'], litres, drained) if prefer == 'salt' else (litres, drained)
            key += rank[first['window']], rank[second['window']], first['litres'], second['litres']
            if best is None or key < best[0]:
                best = (key, {'A': first, 'B': second})
    require(best is not None, 'NO_WATERING_PLAN')
    return best[1]
