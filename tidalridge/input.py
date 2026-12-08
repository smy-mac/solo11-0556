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


def validate(command, data, lesson=False):
    require(type(data) is dict, 'INVALID_OBJECT')
    identifier(data.get('scene'))
    identifier(data.get('event'))
    common = 'scene event expected_revision'.split()
    if command == 'load':
        fields(data, common + 'rules mode segments'.split())
        integer(data['expected_revision'], 0, 0)
        integer(data['rules'], 1, 1)
        mode = data['mode']
        require(mode in (*GROUPS, 'joint'), 'INVALID_MODE')
        fields(data['segments'], ENDS)
        names = {key for group in groups(mode) for key in GROUPS[group].split()}
        marked = 0
        for row in data['segments'].values():
            if mode == 'profile' and type(row) is dict and 'lower_f_capacity' in row:
                fields(row, names | {'lower_f_capacity'})
                marked += 1
            else:
                fields(row, names)
            for key, value in row.items():
                integer(value, high=3 if key == 'cover' else 1000)
            if 'target' in row:
                require(1 <= row['cliff_gap'] <= row['target'], 'INVALID_CLIFF')
            if 'fence' in row:
                require(row['fence'] <= row['fence_capacity'], 'INVALID_FENCE')
            if 'water' in row:
                require(row['water_capacity'] >= max(1, row['water']), 'INVALID_WATER')
            if 'lower_f_capacity' in row:
                require(row['lower_f'] <= row['lower_f_capacity'], 'INVALID_CAPACITY')
        require(marked in (0, len(ENDS)), 'INVALID_FIELDS')
        return
    mode = 'joint' if command == 'step' else command
    names = set(common + ['tick'])
    for group in groups(mode):
        names.update(ACTIONS[group].split())
    extras = {'drift': ['cover_before'], 'roots': ['wave', 'bed_delta']}
    if lesson:
        names.update(('gates', 'outfalls', 'diversion'))
    fields(data, names.union(extras.get(mode, [])))
    integer(data['expected_revision'])
    integer(data['tick'], 1, 256)
    for name, low, high in [('wave', 0, 4 if lesson else 1000), ('bed_delta', -1000, 1000), ('cover_before', 0, 3)]:
        if name in data:
            fields(data[name], ENDS)
            for value in data[name].values():
                integer(value, low, high)
    if lesson:
        fields(data['gates'], ('AB', 'BA'))
        fields(data['outfalls'], ENDS)
        fields(data['diversion'], ('AB', 'BA', 'sea_A', 'sea_B'))
        for group in ('gates', 'outfalls', 'diversion'):
            for value in data[group].values():
                integer(value, 0, 4)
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
    if 'batches' in data:
        require(type(data['batches']) is list and len(data['batches']) <= 16, 'INVALID_BATCHES')
        for batch in data['batches']:
            fields(batch, ('batch', 'segment', 'f', 'c'))
            identifier(batch['batch'])
            require(batch['segment'] in ENDS, 'INVALID_SEGMENT')
            integer(batch['f'])
            integer(batch['c'])


def validate_order(data):
    require(type(data) is dict, 'INVALID_OBJECT')
    identifier(data.get('scene'))
    fields(data, ('scene', 'ticks', 'require'))
    require(type(data['ticks']) is list and 1 <= len(data['ticks']) <= 4, 'INVALID_TICKS')
    ids = []
    for tick in data['ticks']:
        fields(tick, ('wave', 'gates', 'outfalls', 'batches'))
        fields(tick['wave'], ENDS)
        fields(tick['gates'], ('AB', 'BA'))
        fields(tick['outfalls'], ENDS)
        for group in ('wave', 'gates', 'outfalls'):
            for value in tick[group].values():
                integer(value, 0, 4)
        require(type(tick['batches']) is list and len(tick['batches']) <= 16, 'INVALID_BATCHES')
        for batch in tick['batches']:
            fields(batch, ('batch', 'segment', 'f', 'c'))
            identifier(batch['batch'])
            require(batch['segment'] in ENDS, 'INVALID_SEGMENT')
            integer(batch['f'])
            integer(batch['c'])
            ids.append(batch['batch'])
    require(len(ids) == len(set(ids)), 'INVALID_BATCHES')
    required = data['require']
    fields(required, ('batches', 'restored'))
    require(type(required['batches']) is list and type(required['restored']) is list, 'INVALID_REQUIRE')
    for batch_id in required['batches']:
        identifier(batch_id)
    require(set(required['batches']) <= set(ids), 'INVALID_REQUIRE')
    require(all(segment in ENDS for segment in required['restored']), 'INVALID_REQUIRE')
