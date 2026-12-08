"""护砂功簿：在不改动实绩的前提下，对已提交联合演练做离线复算、签单与核销。

复算沿 barrier -> roots -> drift 的完整链条重放：每个撤项版本从首拍之前的
实账快照出发，在独立内存库中逐拍接算，覆盖、水盐与砂账全部由该版本自己的
报文重新推出，绝不共用实绩覆盖。功劳只数指定岸段的场外风损（wind_loss），
清障外运（haul）照常入砂账但不参与计功。
"""
import itertools
import json
import sqlite3
from contextlib import closing

from . import coast, storage
from .input import ENDS, canonical, identifier, integer, require

CREDIT_TABLES = ('credit_books', 'credit_items', 'credit_replays', 'credit_orders')
FIELDS = ('clear', 'litres', 'evaporation')
MAX_ITEMS = 6

SCHEMA = '''
CREATE TABLE IF NOT EXISTS credit_books (
    book_id TEXT PRIMARY KEY, scene TEXT NOT NULL,
    first_tick INTEGER NOT NULL, last_tick INTEGER NOT NULL, segment TEXT NOT NULL,
    UNIQUE(scene, first_tick, last_tick, segment)
);
CREATE TABLE IF NOT EXISTS credit_items (
    book_id TEXT NOT NULL REFERENCES credit_books(book_id),
    item_index INTEGER NOT NULL, team TEXT NOT NULL, tick INTEGER NOT NULL,
    segment TEXT NOT NULL, field TEXT NOT NULL,
    actual TEXT NOT NULL, replacement TEXT NOT NULL,
    PRIMARY KEY(book_id, item_index), UNIQUE(book_id, tick, segment, field)
);
CREATE TABLE IF NOT EXISTS credit_replays (
    book_id TEXT NOT NULL REFERENCES credit_books(book_id),
    mask INTEGER NOT NULL, tick INTEGER NOT NULL, wind_loss INTEGER NOT NULL,
    PRIMARY KEY(book_id, mask, tick)
);
CREATE TABLE IF NOT EXISTS credit_orders (
    book_id TEXT NOT NULL REFERENCES credit_books(book_id),
    order_id TEXT NOT NULL, mask INTEGER NOT NULL, kg INTEGER NOT NULL,
    teams TEXT NOT NULL, signed INTEGER NOT NULL DEFAULT 0,
    redeemed INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(book_id, order_id)
);
'''


def _ensure_schema(db):
    db.executescript(SCHEMA)


def _tables_exist(db):
    names = {row[0] for row in db.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    return all(name in names for name in CREDIT_TABLES)


def _get_book(db, book_id):
    book = db.execute('SELECT * FROM credit_books WHERE book_id=?', (book_id,)).fetchone()
    require(book is not None, 'UNKNOWN_CREDIT')
    return book


def _items(db, book_id):
    return [dict(row) for row in db.execute(
        'SELECT * FROM credit_items WHERE book_id=? ORDER BY item_index', (book_id,))]


def _orders(db, book_id):
    rows = [dict(row) for row in db.execute(
        'SELECT * FROM credit_orders WHERE book_id=? ORDER BY rowid', (book_id,))]
    for row in rows:
        row['teams'] = json.loads(row['teams'])
    return rows


def _validate_value(field, value):
    if field == 'clear':
        require(type(value) is bool, 'INVALID_CLEAR')
    else:
        require(type(value) is int, 'INVALID_INTEGER')
        integer(value)


def _read_field(request, segment, field):
    if field == 'clear':
        return request['clear'][segment]
    return request['irrigation'][segment][field]


def _write_field(request, segment, field, value):
    if field == 'clear':
        request['clear'][segment] = value
    else:
        request['irrigation'][segment][field] = value


def _validate_open(payload):
    require(type(payload) is dict, 'INVALID_OBJECT')
    identifier(payload.get('book'))
    identifier(payload.get('scene'))
    require(payload.get('segment') in ENDS, 'INVALID_SEGMENT')
    integer(payload['first_tick'], 1, 256)
    integer(payload['last_tick'], 1, 256)
    require(payload['first_tick'] <= payload['last_tick'], 'INVALID_INTERVAL')
    require(type(payload['items']) is list and 1 <= len(payload['items']) <= MAX_ITEMS,
            'INVALID_ITEMS')
    items = [dict(item) for item in payload['items']]
    seen = set()
    for index, item in enumerate(items):
        require(type(item) is dict, 'INVALID_OBJECT')
        identifier(item.get('team'))
        require(item['segment'] in ENDS, 'INVALID_SEGMENT')
        require(item['field'] in FIELDS, 'INVALID_FIELD')
        integer(item['tick'], payload['first_tick'], payload['last_tick'])
        key = (item['tick'], item['segment'], item['field'])
        require(key not in seen, 'DUPLICATE_KEY')
        seen.add(key)
        _validate_value(item['field'], item['actual'])
        _validate_value(item['field'], item['replacement'])
        item['item_index'] = index
    return items


def _copy_into_memory(db, scene, start_revision):
    mem = sqlite3.connect(':memory:', isolation_level=None)
    mem.row_factory = sqlite3.Row
    mem.execute('PRAGMA foreign_keys=ON')
    storage.init(mem)
    scene_row = db.execute('SELECT * FROM scenes WHERE scene=?', (scene,)).fetchone()
    require(scene_row is not None, 'UNKNOWN_SCENE')
    mem.execute('INSERT INTO scenes VALUES (?, ?, ?)',
                (scene_row['scene'], scene_row['mode'], scene_row['rules']))
    require(scene_row['mode'] == 'joint', 'COMMAND_CONFLICT')
    for row in db.execute('SELECT * FROM config WHERE scene=?', (scene,)):
        storage.insert(mem, 'config', **{k: row[k] for k in row.keys()})
    start = db.execute('SELECT * FROM events WHERE scene=? AND revision=?',
                       (scene, start_revision)).fetchone()
    require(start is not None, 'UNKNOWN_REVISION')
    mem.execute('INSERT INTO events VALUES (?, ?, ?, ?, ?, ?, ?)',
                tuple(start[k] for k in ('scene', 'revision', 'tick', 'event',
                                         'command', 'request', 'receipt')))
    for table, columns in storage.ENTITIES.items():
        for row in db.execute(
                f'SELECT * FROM {table} WHERE scene=? AND revision=?',
                (scene, start_revision)):
            storage.insert(mem, table, **{k: row[k] for k in columns.split()},
                           scene=scene, revision=start_revision, segment=row['segment'])
    return mem, storage.snapshot(mem, scene, start_revision)


def _wind_loss(mem, scene, revision, segment):
    return mem.execute(
        "SELECT COALESCE(SUM(amount), 0) FROM drift_entries WHERE scene=? AND revision=? "
        "AND segment=? AND destination='wind_loss'",
        (scene, revision, segment)).fetchone()[0]


def _replay_mask(db, scene, segment, beats, items, mask, start_revision):
    """在独立内存库中重放一个版本，返回逐拍场外风损。"""
    mem, state = _copy_into_memory(db, scene, start_revision)
    losses = []
    with closing(mem):
        for event_row in beats:
            revision = event_row['revision']
            request = json.loads(event_row['request'])
            for item in items:
                active = bool(mask & (1 << item['item_index']))
                if not active:
                    _write_field(request, item['segment'], item['field'],
                                 json.loads(item['replacement']))
            mem.execute('INSERT INTO events VALUES (?, ?, ?, ?, ?, ?, ?)',
                        (scene, revision, event_row['tick'], event_row['event'],
                         event_row['command'], canonical(request), None))
            coast.advance(mem, 'step', request, state, revision, None)
            storage.persist(mem, scene, revision, state)
            losses.append((event_row['tick'], _wind_loss(mem, scene, revision, segment)))
    return losses


def _compute_replays(db, book, items):
    scene, segment = book['scene'], book['segment']
    first, last = book['first_tick'], book['last_tick']
    start = db.execute(
        'SELECT * FROM events WHERE scene=? AND tick < ? ORDER BY tick DESC LIMIT 1',
        (scene, first)).fetchone()
    require(start is not None, 'UNKNOWN_REVISION')
    beats = [dict(row) for row in db.execute(
        'SELECT * FROM events WHERE scene=? AND tick BETWEEN ? AND ? ORDER BY tick',
        (scene, first, last))]
    require(len(beats) == last - first + 1, 'TICK_CONFLICT')
    for item in items:
        request = next(json.loads(row['request']) for row in beats if row['tick'] == item['tick'])
        actual = _read_field(request, item['segment'], item['field'])
        require(canonical(actual) == item['actual'], 'CREDIT_INPUT_MISMATCH')
    results = {}
    for mask in range(1 << len(items)):
        results[mask] = _replay_mask(db, scene, segment, beats, items, mask, start['revision'])
    return results


def _credit_totals(db, book_id, item_count):
    totals = {}
    for mask in range(1 << item_count):
        totals[mask] = db.execute(
            'SELECT COALESCE(SUM(wind_loss), 0) FROM credit_replays WHERE book_id=? AND mask=?',
            (book_id, mask)).fetchone()[0]
    credit = {mask: max(0, totals[0] - total) for mask, total in totals.items()}
    return totals, credit


def _violation(credit, item_count, candidates):
    """候选已签单集合是否满足任取子集的成对额度条件，返回首个违例子集。"""
    if not candidates:
        return None
    full_mask = (1 << item_count) - 1
    if sum(order['kg'] for order in candidates) > credit[full_mask]:
        return sorted(order['order_id'] for order in candidates)
    for size in range(1, len(candidates) + 1):
        for subset in itertools.combinations(candidates, size):
            mask = 0
            for order in subset:
                mask |= order['mask']
            if sum(order['kg'] for order in subset) > credit[mask]:
                return sorted(order['order_id'] for order in subset)
    return None


def open_book(db, payload):
    items = [dict(item) for item in _validate_open(payload)]
    scene = payload['scene']
    descriptor = db.execute('SELECT mode FROM scenes WHERE scene=?', (scene,)).fetchone()
    require(descriptor is not None, 'UNKNOWN_SCENE')
    require(descriptor[0] == 'joint', 'COMMAND_CONFLICT')
    with storage.writing(db):
        _ensure_schema(db)
        duplicate = db.execute(
            'SELECT * FROM credit_books WHERE scene=? AND first_tick=? AND last_tick=? AND segment=?',
            (scene, payload['first_tick'], payload['last_tick'], payload['segment'])).fetchone()
        if duplicate is not None:
            require(duplicate['book_id'] == payload['book'], 'CREDIT_BOOK_CONFLICT')
            stored = _items(db, payload['book'])
            same = len(stored) == len(items) and all(
                (row['team'], row['tick'], row['segment'], row['field'],
                 row['actual'], row['replacement']) ==
                (item['team'], item['tick'], item['segment'], item['field'],
                 canonical(item['actual']), canonical(item['replacement']))
                for row, item in zip(stored, items))
            require(same, 'CREDIT_BOOK_CONFLICT')
            return show_book(db, payload['book'])
        clash = db.execute('SELECT 1 FROM credit_books WHERE book_id=?',
                           (payload['book'],)).fetchone()
        require(clash is None, 'CREDIT_BOOK_CONFLICT')
        for item in items:
            item['actual'] = canonical(item['actual'])
            item['replacement'] = canonical(item['replacement'])
        replays = _compute_replays(db, payload, items)
        storage.insert(db, 'credit_books', book_id=payload['book'], scene=scene,
                       first_tick=payload['first_tick'], last_tick=payload['last_tick'],
                       segment=payload['segment'])
        for item in items:
            storage.insert(db, 'credit_items', book_id=payload['book'], **item)
        for mask, losses in replays.items():
            for tick, loss in losses:
                storage.insert(db, 'credit_replays', book_id=payload['book'],
                               mask=mask, tick=tick, wind_loss=loss)
        return show_book(db, payload['book'])


def _validate_order(db, book, payload):
    identifier(payload.get('order'))
    picked = payload['items']
    require(type(picked) is list and 1 <= len(picked) <= MAX_ITEMS, 'INVALID_ITEMS')
    require(all(type(value) is int for value in picked), 'INVALID_INTEGER')
    require(len(picked) == len(set(picked)), 'DUPLICATE_KEY')
    count = db.execute('SELECT COUNT(*) FROM credit_items WHERE book_id=?',
                       (book['book_id'],)).fetchone()[0]
    require(all(0 <= value < count for value in picked), 'INVALID_ITEM_INDEX')
    integer(payload['kg'], 1, 1000000)
    mask = 0
    teams = []
    for index in picked:
        mask |= 1 << index
        item = db.execute('SELECT team FROM credit_items WHERE book_id=? AND item_index=?',
                          (book['book_id'], index)).fetchone()
        if item['team'] not in teams:
            teams.append(item['team'])
    return mask, teams


def sign_order(db, payload):
    require(type(payload) is dict, 'INVALID_OBJECT')
    with storage.writing(db):
        _ensure_schema(db)
        book = _get_book(db, payload.get('book'))
        mask, teams = _validate_order(db, book, payload)
        existing = db.execute('SELECT * FROM credit_orders WHERE book_id=? AND order_id=?',
                              (book['book_id'], payload['order'])).fetchone()
        if existing is not None:
            require(existing['mask'] == mask and existing['kg'] == payload['kg']
                    and json.loads(existing['teams']) == teams, 'CREDIT_ORDER_CONFLICT')
            return _order_view(dict(existing, teams=teams))
        count = db.execute('SELECT COUNT(*) FROM credit_items WHERE book_id=?',
                           (book['book_id'],)).fetchone()[0]
        taken = set()
        for order in _orders(db, book['book_id']):
            for index in range(count):
                if order['mask'] & (1 << index):
                    taken.add(index)
        require(not (taken & set(payload['items'])), 'CREDIT_ITEM_TAKEN')
        _, credit = _credit_totals(db, book['book_id'], count)
        candidate = dict(order_id=payload['order'], mask=mask, kg=payload['kg'], teams=teams)
        violation = _violation(credit, count, _orders(db, book['book_id']) + [candidate])
        require(violation is None, 'CREDIT_EXCEEDED')
        storage.insert(db, 'credit_orders', book_id=book['book_id'], order_id=payload['order'],
                       mask=mask, kg=payload['kg'], teams=canonical(teams), signed=1, redeemed=0)
        return _order_view(dict(candidate, signed=1, redeemed=0))


def redeem_order(db, payload):
    require(type(payload) is dict, 'INVALID_OBJECT')
    identifier(payload.get('book'))
    identifier(payload.get('order'))
    teams = payload.get('teams')
    require(type(teams) is list and 1 <= len(teams) <= MAX_ITEMS, 'INVALID_TEAMS')
    for team in teams:
        identifier(team)
    with storage.writing(db):
        _ensure_schema(db)
        book = _get_book(db, payload['book'])
        row = db.execute('SELECT * FROM credit_orders WHERE book_id=? AND order_id=?',
                         (book['book_id'], payload['order'])).fetchone()
        require(row is not None, 'UNKNOWN_CREDIT_ORDER')
        order_teams = json.loads(row['teams'])
        require(set(teams) == set(order_teams), 'CREDIT_REDEMPTION_TEAMS')
        db.execute('UPDATE credit_orders SET redeemed=1 WHERE book_id=? AND order_id=?',
                   (book['book_id'], payload['order']))
        result = dict(row, teams=order_teams, redeemed=1)
        return _order_view(result)


def _order_view(row):
    return dict(order=row['order_id'], mask=row['mask'], kg=row['kg'], teams=row['teams'],
                signed=row.get('signed', 1), redeemed=row.get('redeemed', 0))


def _replay_views(db, book_id, item_count):
    totals, credit = _credit_totals(db, book_id, item_count)
    views = []
    for mask in range(1 << item_count):
        ticks = [dict(tick=row['tick'], wind_loss=row['wind_loss']) for row in db.execute(
            'SELECT tick, wind_loss FROM credit_replays WHERE book_id=? AND mask=? ORDER BY tick',
            (book_id, mask))]
        views.append(dict(mask=mask, ticks=ticks, total=totals[mask], credit_kg=credit[mask]))
    return views, credit


def query_book(db, payload):
    """只读建议：复算成效、各拍风损、草稿可签性与稳定的默认签法。"""
    require(type(payload) is dict, 'INVALID_OBJECT')
    db.execute('BEGIN')
    try:
        require(_tables_exist(db), 'UNKNOWN_CREDIT')
        book = _get_book(db, payload.get('book'))
        items = _items(db, book['book_id'])
        item_count = len(items)
        replays, credit = _replay_views(db, book['book_id'], item_count)
        signed = _orders(db, book['book_id'])
        drafts = payload.get('drafts', [])
        require(type(drafts) is list and len(drafts) <= MAX_ITEMS, 'INVALID_DRAFTS')
        views = []
        for draft in drafts:
            mask, teams = _draft_mask(db, book, draft, items)
            requested = draft['kg']
            alone_ok = requested <= credit[mask]
            violation = _violation(credit, item_count, signed + [
                dict(order_id=draft['order'], mask=mask, kg=requested, teams=teams)])
            views.append(dict(order=draft['order'], items=draft['items'], mask=mask,
                              teams=teams, kg_requested=requested, credit_kg=credit[mask],
                              feasible=alone_ok and violation is None,
                              violating_subset=violation))
        return dict(book=_book_view(book), items=items, replays=replays,
                    signed_orders=[_order_view(row) for row in signed],
                    drafts=views, default=_default_plan(credit, item_count, signed, views))
    finally:
        db.rollback()


def _draft_mask(db, book, draft, items):
    identifier(draft.get('order'))
    picked = draft['items']
    require(type(picked) is list and 1 <= len(picked) <= MAX_ITEMS, 'INVALID_ITEMS')
    require(len(picked) == len(set(picked)), 'DUPLICATE_KEY')
    require(all(type(value) is int and 0 <= value < len(items) for value in picked),
            'INVALID_ITEM_INDEX')
    integer(draft['kg'], 1, 1000000)
    mask = 0
    teams = []
    for index in picked:
        mask |= 1 << index
        team = items[index]['team']
        if team not in teams:
            teams.append(team)
    return mask, teams


def _default_plan(credit, item_count, signed, drafts):
    """稳定默认：能各自独立成立的单队单按登记序全签；互相挤占则撤回全部单队
    建议，改出一张覆盖全部申请作业的联名单。排序只依赖登记序号与单号。"""
    ordered = sorted(drafts, key=lambda d: (min(d['items']), d['order']))
    accepted = []
    blocked = []
    for draft in ordered:
        candidate = dict(order_id=draft['order'], mask=draft['mask'],
                         kg=draft['kg_requested'], teams=draft['teams'])
        own_ok = draft['kg_requested'] <= credit[draft['mask']]
        violation = None if not own_ok else _violation(
            credit, item_count, signed + accepted + [candidate])
        if own_ok and violation is None:
            accepted.append(candidate)
        else:
            blocked.append(draft)
    if not blocked:
        return dict(kind='solo', solo_orders=[d['order'] for d in ordered], joint=None,
                    note='每张单队单都有独立复算成效且互不挤占，按登记序分别签发。')
    union_mask = 0
    teams, requested = [], []
    for draft in ordered:
        union_mask |= draft['mask']
        requested.append(draft['kg_requested'])
        for team in draft['teams']:
            if team not in teams:
                teams.append(team)
    kg = min(credit[union_mask], min(requested))
    joint = dict(items=sorted({i for d in ordered for i in d['items']}),
                 teams=teams, kg=kg)
    joint_viable = kg > 0 and _violation(
        credit, item_count, signed + [dict(order_id='joint', mask=union_mask, kg=kg,
                                           teams=teams)]) is None
    return dict(kind='joint' if joint_viable else 'none',
                solo_orders=[], joint=joint if joint_viable else None,
                blocked_orders=[d['order'] for d in blocked],
                note=('单队单合起来超过联合复算成效，默认撤回各单队建议，'
                      '改由榜上队伍合签一张联名单；联名单须全体队伍一同核销。')
                if joint_viable else
                '现有已签单已占满额度，单队单与联名单均无可签空间。')


def _book_view(book):
    return dict(book=book['book_id'], scene=book['scene'], first_tick=book['first_tick'],
                last_tick=book['last_tick'], segment=book['segment'])


def show_book(db, book_id):
    db.execute('BEGIN')
    try:
        require(_tables_exist(db), 'UNKNOWN_CREDIT')
        book = _get_book(db, book_id)
        items = _items(db, book_id)
        replays, _ = _replay_views(db, book_id, len(items))
        for item in items:
            item['actual'] = json.loads(item['actual'])
            item['replacement'] = json.loads(item['replacement'])
        return dict(book=_book_view(book), items=items, replays=replays,
                    orders=[_order_view(row) for row in _orders(db, book_id)])
    finally:
        db.rollback()
