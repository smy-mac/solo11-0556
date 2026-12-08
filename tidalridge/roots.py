from fractions import Fraction


def salinity(row):
    return str(Fraction(row['salt'], row['water'])) if row['water'] else None


def advance(row, segment, wave, irrigation, bed_delta, record, rules=1):
    litres = irrigation['litres']
    salt = litres * irrigation['grams_per_litre']
    total_water = row['water'] + wave + litres
    total_salt = row['salt'] + 2 * wave + salt
    drainage = max(0, total_water - row['water_capacity'])
    if rules == 1:
        drained_salt = total_salt * drainage // total_water if total_water else 0
    else:
        # rules 2: exact rational salt split; zero-water beats drain no salt.
        drained_salt = Fraction(total_salt * drainage, total_water) if total_water else Fraction(0)
    evaporation = min(irrigation['evaporation'], total_water - drainage)
    root = f'{segment}.root'
    for kind, material, amount, source, destination in (
        ('wave_water', 'W', wave, 'wave', root), ('wave_salt', 'S', 2 * wave, 'wave', root),
        ('irrigation_water', 'W', litres, 'irrigation', root), ('irrigation_salt', 'S', salt, 'irrigation', root),
        ('drain_water', 'W', drainage, root, 'drain'), ('drain_salt', 'S', drained_salt, root, 'drain'),
        ('evaporation', 'W', evaporation, root, 'air'),
    ):
        record('roots', segment, kind, material, amount, source, destination)
    water, salt = total_water - drainage - evaporation, total_salt - drained_salt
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
