import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from .input import canonical, require
from .repair import gap
from .roots import salinity

# Column order defines both the schema and snapshot mapping.
ENTITIES = {
    'lower_beach': 'lower_f lower_c', 'upper_beach': 'upper_f upper_c',
    'cliffs': 'cliff', 'dunes': 'dune bed_delta', 'fences': 'fence',
    'root_zone': 'water salt root_bed_delta',
    'plants': 'cover vegetation cover_before previous reasons recovered',
}
TEXT = {'cliff', 'vegetation', 'previous', 'reasons'}
SCHEMA = '''
CREATE TABLE IF NOT EXISTS scenes (
    scene TEXT PRIMARY KEY, mode TEXT NOT NULL, rules INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    scene TEXT REFERENCES scenes(scene), revision INTEGER, tick INTEGER NOT NULL,
    event TEXT NOT NULL, command TEXT NOT NULL, request TEXT NOT NULL, receipt TEXT,
    PRIMARY KEY(scene, revision), UNIQUE(scene, event), UNIQUE(scene, tick)
);
CREATE TABLE IF NOT EXISTS config (
    scene TEXT REFERENCES scenes(scene), segment TEXT,
    target INTEGER, cliff_gap INTEGER, fence_capacity INTEGER, water_capacity INTEGER,
    PRIMARY KEY(scene, segment)
);
CREATE TABLE IF NOT EXISTS batches (
    scene TEXT, revision INTEGER, sequence INTEGER, batch TEXT, segment TEXT,
    f INTEGER, c INTEGER, reason TEXT, gap_before INTEGER, gap_after INTEGER,
    cliff_before TEXT, cliff_after TEXT,
    PRIMARY KEY(scene, batch), UNIQUE(scene, revision, sequence),
    FOREIGN KEY(scene, revision) REFERENCES events(scene, revision),
    FOREIGN KEY(scene, segment) REFERENCES config(scene, segment)
);
CREATE TABLE IF NOT EXISTS balances (
    scene TEXT, revision INTEGER, water INTEGER NOT NULL, quota INTEGER NOT NULL,
    PRIMARY KEY(scene, revision),
    FOREIGN KEY(scene, revision) REFERENCES events(scene, revision)
);
CREATE TABLE IF NOT EXISTS watering (
    scene TEXT, revision INTEGER, segment TEXT, litres INTEGER NOT NULL, window TEXT,
    PRIMARY KEY(scene, revision, segment),
    FOREIGN KEY(scene, revision) REFERENCES events(scene, revision),
    FOREIGN KEY(scene, segment) REFERENCES config(scene, segment)
);
'''


@contextmanager
def connect(path, readonly=False):
    target = Path(path).resolve().as_uri() + '?mode=ro' if readonly else path
    db = sqlite3.connect(target, uri=readonly, isolation_level=None)
    db.row_factory = sqlite3.Row
    try:
        db.execute('PRAGMA foreign_keys=ON')
        yield db
    finally:
        db.close()


@contextmanager
def writing(db):
    db.execute('BEGIN IMMEDIATE')
    try:
        yield
        db.commit()
    except BaseException:
        db.rollback()
        raise


def init(db):
    with writing(db):
        version = db.execute('PRAGMA user_version').fetchone()[0]
        if version not in (0, 1):
            raise sqlite3.DatabaseError('UNSUPPORTED_SCHEMA')
        for statement in SCHEMA.strip().split(';'):
            if statement.strip():
                db.execute(statement)
        for table, columns in ENTITIES.items():
            definitions = ', '.join(f'{c} {"TEXT" if c in TEXT else "INTEGER"}' for c in columns.split())
            db.execute(f'''CREATE TABLE IF NOT EXISTS {table} (
                scene TEXT, revision INTEGER, segment TEXT, {definitions},
                PRIMARY KEY(scene, revision, segment),
                FOREIGN KEY(scene, revision) REFERENCES events(scene, revision),
                FOREIGN KEY(scene, segment) REFERENCES config(scene, segment))''')
        for subsystem in ('profile', 'drift', 'roots'):
            db.execute(f'''CREATE TABLE IF NOT EXISTS {subsystem}_entries (
                scene TEXT, revision INTEGER, sequence INTEGER, segment TEXT, kind TEXT,
                material TEXT, amount INTEGER, source TEXT, destination TEXT,
                PRIMARY KEY(scene, revision, sequence),
                FOREIGN KEY(scene, revision) REFERENCES events(scene, revision),
                FOREIGN KEY(scene, segment) REFERENCES config(scene, segment))''')
        db.execute('PRAGMA user_version=1')


def insert(db, table, **row):
    db.execute(f'INSERT INTO {table} ({", ".join(row)}) VALUES ({", ".join("?" for _ in row)})',
               tuple(row.values()))


def event_at(db, scene, revision=None):
    if revision is None:
        return db.execute('SELECT * FROM events WHERE scene=? ORDER BY revision DESC LIMIT 1', (scene,)).fetchone()
    return db.execute('SELECT * FROM events WHERE scene=? AND revision=?', (scene, revision)).fetchone()


def balance_at(db, scene, revision):
    row = db.execute('SELECT water, quota FROM balances WHERE scene=? AND revision=?',
                     (scene, revision)).fetchone()
    return dict(row) if row is not None else None


def persist(db, scene, revision, state):
    for table, columns in ENTITIES.items():
        keys = columns.split()
        for segment, row in state.items():
            if keys[0] not in row:
                continue
            values = {key: row[key] for key in keys if key in row}
            if 'reasons' in values:
                values['reasons'] = canonical(values['reasons'])
            insert(db, table, scene=scene, revision=revision, segment=segment, **values)


def snapshot(db, scene, revision):
    state = {}
    for source in db.execute('SELECT * FROM config WHERE scene=? ORDER BY segment', (scene,)):
        state[source['segment']] = {k: source[k] for k in source.keys() if k not in ('scene', 'segment') and source[k] is not None}
    for table in ENTITIES:
        for source in db.execute(f'SELECT * FROM {table} WHERE scene=? AND revision=?', (scene, revision)):
            row = state[source['segment']]
            row.update({k: source[k] for k in source.keys() if k not in ('scene', 'revision', 'segment') and (k != 'upper_c' or source[k] is not None)})
    for row in state.values():
        if 'cliff' in row:
            row['gap'] = gap(row)
        if 'fence' in row:
            row['fence_space'] = row['fence_capacity'] - row['fence']
            row['fence_full'] = row['fence_space'] == 0
            row['bed_delta_mm'] = row['bed_delta']
        if 'water' in row:
            row['salinity'] = salinity(row)
            row['reasons'] = json.loads(row['reasons'])
            row['recovered'] = bool(row['recovered'])
            if 'bed_delta_mm' not in row:
                row['bed_delta_mm'] = row['root_bed_delta']
    return state


def rows_at(db, table, scene, revision):
    if table == 'config':
        return [dict(row) for row in db.execute('SELECT * FROM config WHERE scene=? ORDER BY segment', (scene,))]
    if table == 'balances':
        return [dict(row) for row in db.execute('SELECT * FROM balances WHERE scene=? AND revision=?',
                                                (scene, revision))]
    ordering = 'segment' if table in ENTITIES or table == 'watering' else 'sequence'
    return [dict(row) for row in db.execute(
        f'SELECT * FROM {table} WHERE scene=? AND revision=? ORDER BY {ordering}', (scene, revision))]


def show(db, scene, revision=None):
    event = event_at(db, scene, revision)
    require(event is not None, 'UNKNOWN_REVISION' if revision is not None else 'UNKNOWN_SCENE')
    revision = event['revision']
    entries = []
    for subsystem in ('profile', 'drift', 'roots'):
        for row in rows_at(db, f'{subsystem}_entries', scene, revision):
            entries.append(dict(row, subsystem=subsystem, id=f'{scene}:{revision}:{row["sequence"]}'))
    mode, rules = db.execute('SELECT mode, rules FROM scenes WHERE scene=?', (scene,)).fetchone()
    receipt = dict(scene=scene, revision=revision, tick=event['tick'], event=event['event'], mode=mode,
                   rules=rules, segments=snapshot(db, scene, revision), command=event['command'],
                   request=json.loads(event['request']), batches=rows_at(db, 'batches', scene, revision),
                   entries=sorted(entries, key=lambda entry: entry['sequence']))
    balance = balance_at(db, scene, revision)
    if balance is not None:
        receipt['balances'] = balance
    orders = rows_at(db, 'watering', scene, revision)
    if orders:
        receipt['watering'] = {row['segment']: dict(litres=row['litres'], window=row['window'])
                               for row in orders}
    return receipt
