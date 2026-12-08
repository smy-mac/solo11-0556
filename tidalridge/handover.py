"""交班单离线办理：精确盐账上的整克签发。

报拍（``coast.submit``）始终按精确有理数盐账结算；本模块只读取实账，
把逐拍实排盐量签发成两岸都能对上的整克交班单，整数绝不回流进盐账。

签发规则（对截止拍 ``T`` 的整段 1..T 生效，已签前缀 1..P 固定不动）：

* 每岸每拍的整克数只能取该拍实排盐量的下整或上整；
* 任一拍上，每岸累计整克数落在该岸累计实排量的下整与上整之间；
* 两岸累计整克合计等于两岸累计实排合计四舍五入（半克进一）的结果。

求解按整段做动态规划，不逐拍贪心；两种优先原则各自取整段最优，平局用
同一条确定性字典序裁决，保证重开库结果稳定。
"""
import json
from fractions import Fraction

from . import storage
from .input import canonical, fields, identifier, require

PRIORITIES = ('entry', 'cumulative')
PRIORITY_TITLE = {
    'entry': 'entry_line_abs_error',       # 逐笔排水分录绝对误差合计最低
    'cumulative': 'cumulative_abs_error',  # 逐拍各岸累计绝对误差合计最低
}
DEFAULT_PRIORITY = 'entry'


def half_up(value):
    """非负有理数四舍五入到整数，半克进一。"""
    return (value.numerator * 2 + value.denominator) // (value.denominator * 2)


def validate_request(data):
    require(type(data) is dict, 'INVALID_OBJECT')
    identifier(data.get('scene'))
    identifier(data.get('sheet'))
    require(type(data.get('last_tick')) is int and 1 <= data['last_tick'] <= 256, 'INVALID_INTEGER')
    priority = data.get('priority', DEFAULT_PRIORITY)
    require(priority in PRIORITIES, 'INVALID_PRIORITY')
    fields(data, ('scene', 'sheet', 'last_tick') +
           (('priority',) if 'priority' in data else ()))
    return priority


def drain_ledger(db, scene, last_tick):
    """从 roots 分录重放到 last_tick 的逐拍逐岸实排盐量（精确分数）。"""
    rows = db.execute('''
        SELECT e.tick AS tick, r.segment AS segment, r.amount AS amount, r.amount_text AS amount_text
        FROM roots_entries r JOIN events e ON e.scene = r.scene AND e.revision = r.revision
        WHERE r.scene = ? AND r.kind = 'drain_salt' AND e.tick <= ?
        ORDER BY e.tick, r.segment''', (scene, last_tick)).fetchall()
    actuals = {}
    for row in rows:
        value = Fraction(row['amount_text']) if row['amount_text'] is not None else Fraction(row['amount'])
        actuals.setdefault(row['tick'], {})[row['segment']] = value
    require(set(actuals) == set(range(1, last_tick + 1)), 'HANDOVER_TICK_CONFLICT')
    require(all(set(beat) == {'A', 'B'} for beat in actuals.values()), 'HANDOVER_TICK_CONFLICT')
    return actuals


def signed_prefix(db, scene):
    """已签交班单按拍拼成的前缀，返回 (已签截止拍, 逐拍克数)。"""
    headers = db.execute('SELECT * FROM handover_headers WHERE scene=? ORDER BY first_tick', (scene,)).fetchall()
    lines = {}
    expected_first = 1
    for header in headers:
        require(header['first_tick'] == expected_first, 'HANDOVER_TICK_CONFLICT')
        grams = {}
        for line in db.execute('SELECT * FROM handover_lines WHERE scene=? AND sheet=? ORDER BY tick, segment',
                               (scene, header['sheet'])):
            grams.setdefault(line['tick'], {})[line['segment']] = line['grams']
        require(set(grams) == set(range(header['first_tick'], header['last_tick'] + 1)),
                'HANDOVER_PREFIX_CONFLICT')
        for tick, beat in grams.items():
            require(set(beat) == {'A', 'B'}, 'HANDOVER_PREFIX_CONFLICT')
            lines[tick] = beat
        expected_first = header['last_tick'] + 1
    return expected_first - 1, lines


def _choices(value):
    """非负有理数的下整与上整；整数时下整等于上整。"""
    floor = value.numerator // value.denominator
    ceil = floor if value.denominator == 1 else floor + 1
    return floor, ceil


def _tie_key(path):
    """稳定平局裁决：同一目标误差下逐拍让 A 岸优先拿到克数，再让 B 岸尽量小。

    两岸地位对称，不逐拍贪心；这里只在整段最优解之间做确定性排序，
    重开库、重放都得到同一张单。键越小越优先，故 A 克数取负。
    """
    return tuple((-g_a, g_b) for g_a, g_b in path)


def solve(actuals, prefix, first_tick, last_tick, objective):
    """整段动态规划。

    状态是两岸累计已签整克 ``(cg_a, cg_b)``；每拍只从各岸实排量的
    下整/上整中选克数，逐拍套用累计区间与合计四舍五入约束。
    返回 ``(新段逐拍 (A克, B克), 目标误差)`` 或无解时 ``None``。
    """
    start_a = sum(prefix[t]['A'] for t in range(1, first_tick))
    start_b = sum(prefix[t]['B'] for t in range(1, first_tick))
    cum_actual = {'A': Fraction(0), 'B': Fraction(0)}
    for tick in range(1, first_tick):
        cum_actual['A'] += actuals[tick]['A']
        cum_actual['B'] += actuals[tick]['B']
    # 每个累计状态保留全部可行路径：不同路径可能殊途同归到同一终态，
    # 平局裁决要在所有整段可行路径之间做，不能在中间状态提前剪枝。
    # 状态键 (cg_a, cg_b) -> 路径列表；每拍状态至多 4 个、每状态至多 2 条。
    states = {(start_a, start_b): [()]}
    for tick in range(first_tick, last_tick + 1):
        cum_actual['A'] += actuals[tick]['A']
        cum_actual['B'] += actuals[tick]['B']
        bounds = {s: _choices(cum_actual[s]) for s in ('A', 'B')}
        required_total = half_up(cum_actual['A'] + cum_actual['B'])
        beat_choices = {s: _choices(actuals[tick][s]) for s in ('A', 'B')}
        nxt = {}
        for (cg_a, cg_b), paths in states.items():
            for path in paths:
                for g_a in beat_choices['A']:
                    for g_b in beat_choices['B']:
                        # 每岸每拍只能签该拍实排量的下整或上整。
                        na, nb = cg_a + g_a, cg_b + g_b
                        if not (bounds['A'][0] <= na <= bounds['A'][1] and
                                bounds['B'][0] <= nb <= bounds['B'][1]):
                            continue
                        if na + nb != required_total:
                            continue
                        nxt.setdefault((na, nb), []).append(path + ((g_a, g_b),))
        states = nxt
        if not states:
            return None
    all_paths = [path for paths in states.values() for path in paths]
    if objective == 'entry':
        def score(path):
            return sum(abs(Fraction(path[t][i]) - actuals[first_tick + t][segment])
                       for t in range(len(path)) for i, segment in enumerate(('A', 'B')))
    else:
        def score(path):
            total = Fraction(0)
            run_a, run_b = start_a, start_b
            run_actual_a = sum(actuals[t]['A'] for t in range(1, first_tick))
            run_actual_b = sum(actuals[t]['B'] for t in range(1, first_tick))
            for t, (g_a, g_b) in enumerate(path):
                tick = first_tick + t
                run_a, run_b = run_a + g_a, run_b + g_b
                run_actual_a += actuals[tick]['A']
                run_actual_b += actuals[tick]['B']
                total += abs(Fraction(run_a) - run_actual_a) + abs(Fraction(run_b) - run_actual_b)
            return total
    best = min(all_paths, key=lambda path: (score(path), _tie_key(path)))
    return list(best), score(best)


def verify_prefix(actuals, prefix, first_tick):
    """已签前缀本身必须满足三条累计约束，且每拍只取了下整/上整。"""
    cum_actual = {'A': Fraction(0), 'B': Fraction(0)}
    cum_grams = {'A': 0, 'B': 0}
    for tick in range(1, first_tick):
        for segment in ('A', 'B'):
            drained = actuals[tick][segment]
            grams = prefix[tick][segment]
            floor, ceil = _choices(drained)
            if not floor <= grams <= ceil:
                return False
            cum_actual[segment] += drained
            cum_grams[segment] += grams
        for segment in ('A', 'B'):
            floor, ceil = _choices(cum_actual[segment])
            if not floor <= cum_grams[segment] <= ceil:
                return False
        if cum_grams['A'] + cum_grams['B'] != half_up(cum_actual['A'] + cum_actual['B']):
            return False
    return True


def _head(actuals, prefix, first_tick, last_tick, path):
    lines = []
    for offset, tick in enumerate(range(first_tick, last_tick + 1)):
        g_a, g_b = path[offset]
        lines.append({'tick': tick,
                      'A': {'drained': str(actuals[tick]['A']), 'grams': g_a},
                      'B': {'drained': str(actuals[tick]['B']), 'grams': g_b}})
    return lines


def issue(db, data):
    priority = validate_request(data)
    scene, sheet, last_tick = data['scene'], data['sheet'], data['last_tick']
    request = canonical(data)
    with storage.writing(db):
        existing = db.execute('SELECT * FROM handover_headers WHERE scene=? AND sheet=?',
                              (scene, sheet)).fetchone()
        if existing is not None:
            require(existing['request'] == request, 'HANDOVER_CONFLICT')
            return json.loads(existing['receipt'])
        descriptor = db.execute('SELECT rules FROM scenes WHERE scene=?', (scene,)).fetchone()
        require(descriptor is not None, 'UNKNOWN_SCENE')
        latest = storage.event_at(db, scene)
        require(latest is not None and last_tick <= latest['tick'], 'HANDOVER_TICK_CONFLICT')
        prefix_tick, prefix = signed_prefix(db, scene)
        first_tick = prefix_tick + 1
        require(first_tick <= last_tick, 'HANDOVER_TICK_CONFLICT')
        actuals = drain_ledger(db, scene, last_tick)
        require(verify_prefix(actuals, prefix, first_tick), 'HANDOVER_PREFIX_CONFLICT')

        plans = {}
        for principle in PRIORITIES:
            answer = solve(actuals, prefix, first_tick, last_tick, principle)
            require(answer is not None, 'HANDOVER_INFEASIBLE')
            path, error = answer
            plans[principle] = {'principle': PRIORITY_TITLE[principle],
                                'absolute_error': str(error),
                                'lines': _head(actuals, prefix, first_tick, last_tick, path)}
        chosen = plans[priority]
        receipt = dict(scene=scene, sheet=sheet, first_tick=first_tick, last_tick=last_tick,
                       priority=PRIORITY_TITLE[priority], lines=chosen['lines'],
                       scores={PRIORITIES[0]: plans[PRIORITIES[0]],
                               PRIORITIES[1]: plans[PRIORITIES[1]]})
        storage.insert(db, 'handover_headers', scene=scene, sheet=sheet, first_tick=first_tick,
                       last_tick=last_tick, priority=priority, request=request,
                       receipt=canonical(receipt))
        for line in chosen['lines']:
            for segment in ('A', 'B'):
                storage.insert(db, 'handover_lines', scene=scene, sheet=sheet, tick=line['tick'],
                               segment=segment, drained=line[segment]['drained'],
                               grams=line[segment]['grams'])
        return receipt
