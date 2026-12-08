import json
import re

ENDS = ('A', 'B')
GROUPS = {
    'profile': 'lower_f lower_c upper_f upper_c target cliff_gap',
    'drift': 'upper_f dune fence fence_capacity',
    'roots': 'water salt water_capacity cover',
}
ACTIONS = {'profile': 'wave batches', 'drift': 'speed direction clear', 'roots': 'irrigation'}


class InputError(ValueError):
    pass


def require(ok, reason):
    if not ok:
        raise InputError(reason)


def canonical(data):
    return json.dumps(data, sort_keys=True, ensure_ascii=True, separators=(',', ':'))


def read(path):
    def pairs(items):
        result = dict(items)
        require(len(items) == len(result), 'DUPLICATE_KEY')
        return result

    def invalid(_):
        raise InputError('INVALID_NUMBER')

    with open(path, encoding='utf-8') as stream:
        return json.load(stream, object_pairs_hook=pairs, parse_float=invalid, parse_constant=invalid)


def identifier(value):
    require(isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9_-]{1,64}', value), 'INVALID_ID')


def fields(data, names):
    require(type(data) is dict and data.keys() == set(names), 'INVALID_FIELDS')


def integer(value, low=0, high=1000):
    require(type(value) is int and low <= value <= high, 'INVALID_INTEGER')


def groups(mode):
    return tuple(GROUPS) if mode == 'joint' else (mode,)


def validate(command, data, bucket=False):
    require(type(data) is dict, 'INVALID_OBJECT')
    identifier(data.get('scene'))
    identifier(data.get('event'))
    common = 'scene event expected_revision'.split()
    if command == 'load':
        top = common + 'rules mode segments'.split()
        if 'bucket' in data:
            top.append('bucket')
        fields(data, top)
        integer(data['expected_revision'], 0, 0)
        integer(data['rules'], 1, 1)
        mode = data['mode']
        require(mode in (*GROUPS, 'joint'), 'INVALID_MODE')
        if 'bucket' in data:
            require(mode == 'joint', 'INVALID_BUCKET')
            fields(data['bucket'], ('water', 'quota'))
            integer(data['bucket']['water'])
            integer(data['bucket']['quota'])
        fields(data['segments'], ENDS)
        names = {key for group in groups(mode) for key in GROUPS[group].split()}
        for row in data['segments'].values():
            fields(row, names)
            for key, value in row.items():
                integer(value, high=3 if key == 'cover' else 1000)
            if 'target' in row:
                require(1 <= row['cliff_gap'] <= row['target'], 'INVALID_CLIFF')
            if 'fence' in row:
                require(row['fence'] <= row['fence_capacity'], 'INVALID_FENCE')
            if 'water' in row:
                require(row['water_capacity'] >= max(1, row['water']), 'INVALID_WATER')
        return
    mode = 'joint' if command == 'step' else command
    names = set(common + ['tick'])
    for group in groups(mode):
        names.update(ACTIONS[group].split())
    extras = {'drift': ['cover_before'], 'roots': ['wave', 'bed_delta']}
    names = names.union(extras.get(mode, []))
    if bucket:
        names.discard('irrigation')
        names.add('watering')
        if 'prefer' in data:
            names.add('prefer')
    fields(data, names)
    integer(data['expected_revision'])
    integer(data['tick'], 1, 256)
    for name, low, high in [('wave', 0, 1000), ('bed_delta', -1000, 1000), ('cover_before', 0, 3)]:
        if name in data:
            fields(data[name], ENDS)
            for value in data[name].values():
                integer(value, low, high)
    if 'speed' in data:
        integer(data['speed'])
        require(data['direction'] in ('AB', 'BA'), 'INVALID_DIRECTION')
        fields(data['clear'], ENDS)
        require(all(type(v) is bool for v in data['clear'].values()), 'INVALID_CLEAR')
    if 'irrigation' in data:
        fields(data['irrigation'], ENDS)
        for row in data['irrigation'].values():
            fields(row, ('litres', 'grams_per_litre', 'evaporation'))
            for value in row.values():
                integer(value)
    if 'watering' in data:
        fields(data['watering'], ENDS)
        for row in data['watering'].values():
            fields(row, ('litres_min', 'litres_max', 'window', 'min_water', 'max_salt', 'evaporation'))
            integer(row['litres_min'])
            integer(row['litres_max'])
            require(row['litres_min'] <= row['litres_max'], 'INVALID_WATERING')
            require(row['window'] in ('pre', 'post', 'any'), 'INVALID_WINDOW')
            integer(row['min_water'])
            integer(row['max_salt'])
            integer(row['evaporation'])
    if 'prefer' in data:
        require(data['prefer'] in ('water', 'salt'), 'INVALID_PREFER')
    if 'batches' in data:
        require(type(data['batches']) is list and len(data['batches']) <= 16, 'INVALID_BATCHES')
        for batch in data['batches']:
            fields(batch, ('batch', 'segment', 'f', 'c'))
            identifier(batch['batch'])
            require(batch['segment'] in ENDS, 'INVALID_SEGMENT')
            integer(batch['f'])
            integer(batch['c'])
