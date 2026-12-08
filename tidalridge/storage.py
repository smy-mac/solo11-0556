import json
import sqlite3
from contextlib import contextmanager
from fractions import Fraction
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
'''
# Version 2 adds lossless rational storage for rules-2 salt ledgers. Nullable
# text columns hold the exact simplest fraction; the legacy integer column stays
# NULL whenever the value is not an exact integer.
VERSION2_COLUMNS = {
    'root_zone': ('salt_text',),
    'profile_entries': ('amount_text',),
    'drift_entries': ('amount_text',),
    'roots_entries': ('amount_text',),
}
SCHEMA_VERSION = 2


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
        if version not in (0, 1, 2):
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
        # Migrate version 0/1 stores in place; existing integer rows stay valid.
        if version < 2:
            for table, extra in VERSION2_COLUMNS.items():
                existing = {row['name'] for row in db.execute(f'PRAGMA table_info({table})')}
                for column in extra:
                    if column not in existing:
                        db.execute(f'ALTER TABLE {table} ADD COLUMN {column} TEXT')
            for table in ('handover_headers', 'handover_lines'):
                existing = {row['name'] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if table not in existing:
                    if table == 'handover_headers':
                        db.execute('''CREATE TABLE handover_headers (
                            scene TEXT, sheet TEXT, first_tick INTEGER NOT NULL, last_tick INTEGER NOT NULL,
                            priority TEXT NOT NULL, request TEXT NOT NULL, receipt TEXT NOT NULL,
                            PRIMARY KEY(scene, sheet),
                            FOREIGN KEY(scene) REFERENCES scenes(scene))''')
                    else:
                        db.execute('''CREATE TABLE handover_lines (
                            scene TEXT, sheet TEXT, tick INTEGER, segment TEXT,
                            drained TEXT NOT NULL, grams INTEGER NOT NULL,
                            PRIMARY KEY(scene, sheet, tick, segment),
                            FOREIGN KEY(scene, sheet) REFERENCES handover_headers(scene, sheet),
                            FOREIGN KEY(scene, segment) REFERENCES config(scene, segment))''')
        db.execute(f'PRAGMA user_version={SCHEMA_VERSION}')


def insert(db, table, **row):
    db.execute(f'INSERT INTO {table} ({", ".join(row)}) VALUES ({", ".join("?" for _ in row)})',
               tuple(row.values()))


def event_at(db, scene, revision=None):
    if revision is None:
        return db.execute('SELECT * FROM events WHERE scene=? ORDER BY revision DESC LIMIT 1', (scene,)).fetchone()
    return db.execute('SELECT * FROM events WHERE scene=? AND revision=?', (scene, revision)).fetchone()


def persist(db, scene, revision, state):
    for table, columns in ENTITIES.items():
        keys = columns.split()
        for segment, row in state.items():
            if keys[0] not in row:
                continue
            values = {key: row[key] for key in keys if key in row}
            if 'reasons' in values:
                values['reasons'] = canonical(values['reasons'])
            if table == 'root_zone' and isinstance(values.get('salt'), Fraction):
                salt = values.pop('salt')
                values['salt'] = int(salt) if salt.denominator == 1 else None
                values['salt_text'] = str(salt)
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
        if 'salt_text' in row:
            if row.get('salt_text') is not None:
                row['salt'] = Fraction(row.pop('salt_text'))
            else:
                row.pop('salt_text')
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
    ordering = 'segment' if table in ENTITIES or table == 'config' else 'sequence'
    if table == 'config':
        return [dict(row) for row in db.execute('SELECT * FROM config WHERE scene=? ORDER BY segment', (scene,))]
    result = [dict(row) for row in db.execute(
        f'SELECT * FROM {table} WHERE scene=? AND revision=? ORDER BY {ordering}', (scene, revision))]
    for row in result:
        if 'amount_text' in row:
            if row.get('amount_text') is not None:
                row['amount'] = row.pop('amount_text')
            else:
                row.pop('amount_text')
    return result


def show(db, scene, revision=None):
    event = event_at(db, scene, revision)
    require(event is not None, 'UNKNOWN_REVISION' if revision is not None else 'UNKNOWN_SCENE')
    revision = event['revision']
    entries = []
    for subsystem in ('profile', 'drift', 'roots'):
        for row in rows_at(db, f'{subsystem}_entries', scene, revision):
            entries.append(dict(row, subsystem=subsystem, id=f'{scene}:{revision}:{row["sequence"]}'))
    mode, rules = db.execute('SELECT mode, rules FROM scenes WHERE scene=?', (scene,)).fetchone()
    segments = snapshot(db, scene, revision)
    # Receipts use lossless simplest-fraction strings for rational salt.
    for row in segments.values():
        if isinstance(row.get('salt'), Fraction):
            row['salt'] = str(row['salt'])
    return dict(scene=scene, revision=revision, tick=event['tick'], event=event['event'], mode=mode,
                rules=rules, segments=segments, command=event['command'],
                request=json.loads(event['request']), batches=rows_at(db, 'batches', scene, revision),
                entries=sorted(entries, key=lambda entry: entry['sequence']))
