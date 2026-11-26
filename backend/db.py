import json
import os
import secrets
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

from .values import ClientError, bounded_number, required_text

SCHEMA = """
CREATE TABLE IF NOT EXISTS rolls (
    id TEXT PRIMARY KEY,
    code TEXT NOT NULL COLLATE NOCASE UNIQUE,
    mill TEXT NOT NULL,
    fabric TEXT NOT NULL,
    color TEXT NOT NULL,
    length_mm REAL NOT NULL CHECK(length_mm > 0),
    width_mm REAL NOT NULL CHECK(width_mm > 0),
    notes TEXT NOT NULL,
    archived INTEGER NOT NULL DEFAULT 0 CHECK(archived IN (0,1)),
    created INTEGER NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS photos (
    id TEXT PRIMARY KEY,
    roll_id TEXT NOT NULL REFERENCES rolls(id) ON DELETE CASCADE,
    label TEXT NOT NULL,
    filename TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    width INTEGER NOT NULL,
    height INTEGER NOT NULL,
    origin_mm REAL NOT NULL,
    direction INTEGER NOT NULL CHECK(direction IN (-1,1)),
    lane TEXT NOT NULL,
    capture TEXT NOT NULL,
    note TEXT NOT NULL,
    created INTEGER NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS photo_roll ON photos(roll_id, origin_mm, created);
CREATE TABLE IF NOT EXISTS measurements (
    id TEXT PRIMARY KEY,
    roll_id TEXT NOT NULL REFERENCES rolls(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    photo_id TEXT NOT NULL REFERENCES photos(id) ON DELETE CASCADE,
    other_id TEXT REFERENCES photos(id) ON DELETE CASCADE,
    label TEXT NOT NULL,
    request TEXT NOT NULL,
    result TEXT NOT NULL,
    created INTEGER NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS measurement_recent ON measurements(roll_id, kind, created);
CREATE TABLE IF NOT EXISTS calibrations (
    photo_id TEXT PRIMARY KEY REFERENCES photos(id) ON DELETE CASCADE,
    label TEXT NOT NULL,
    anchors TEXT NOT NULL,
    model TEXT NOT NULL,
    revision INTEGER NOT NULL,
    updated INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS defects (
    id TEXT PRIMARY KEY,
    roll_id TEXT NOT NULL REFERENCES rolls(id) ON DELETE CASCADE,
    photo_id TEXT NOT NULL REFERENCES photos(id) ON DELETE CASCADE,
    label TEXT NOT NULL,
    category TEXT NOT NULL,
    severity TEXT NOT NULL CHECK(severity IN ('minor','major','critical')),
    state TEXT NOT NULL CHECK(state IN ('new','confirmed','dismissed')),
    rect TEXT NOT NULL,
    roll_start REAL NOT NULL,
    roll_end REAL NOT NULL,
    source_measurement TEXT REFERENCES measurements(id) ON DELETE SET NULL,
    note TEXT NOT NULL,
    created INTEGER NOT NULL,
    updated INTEGER NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS defects_roll_range ON defects(roll_id, roll_start, roll_end);
CREATE TABLE IF NOT EXISTS tickets (
    id TEXT PRIMARY KEY,
    roll_id TEXT NOT NULL REFERENCES rolls(id) ON DELETE CASCADE,
    label TEXT NOT NULL,
    demand_mm REAL NOT NULL,
    margin_mm REAL NOT NULL,
    start_mm REAL NOT NULL,
    end_mm REAL NOT NULL,
    pattern_id TEXT REFERENCES measurements(id) ON DELETE SET NULL,
    note TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('draft','held','issued','void')),
    created INTEGER NOT NULL,
    updated INTEGER NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS tickets_at_roll ON tickets(roll_id, state, start_mm, end_mm);
CREATE TABLE IF NOT EXISTS events (
    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
    roll_id TEXT NOT NULL REFERENCES rolls(id) ON DELETE CASCADE,
    subject_id TEXT NOT NULL,
    action TEXT NOT NULL,
    detail TEXT NOT NULL,
    created INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS roll_events ON events(roll_id, sequence);
CREATE TABLE IF NOT EXISTS proofs (
    id TEXT PRIMARY KEY,
    roll_id TEXT NOT NULL REFERENCES rolls(id) ON DELETE CASCADE,
    label TEXT NOT NULL,
    snapshot TEXT NOT NULL,
    created INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS proofs_by_roll ON proofs(roll_id, created);
CREATE TABLE IF NOT EXISTS warp_groups (
    id TEXT PRIMARY KEY,
    roll_id TEXT NOT NULL REFERENCES rolls(id) ON DELETE CASCADE,
    label TEXT NOT NULL,
    policy TEXT NOT NULL CHECK(policy IN ('longest-mark','mutual-evidence')),
    basis TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('active','superseded')),
    member_count INTEGER NOT NULL,
    observed_start REAL NOT NULL,
    observed_end REAL NOT NULL,
    observed_length_mm REAL NOT NULL,
    representative_defect TEXT REFERENCES defects(id) ON DELETE SET NULL,
    created INTEGER NOT NULL,
    updated INTEGER NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS warp_groups_roll ON warp_groups(roll_id, state, created);
CREATE TABLE IF NOT EXISTS warp_group_members (
    group_id TEXT NOT NULL REFERENCES warp_groups(id) ON DELETE CASCADE,
    defect_id TEXT NOT NULL REFERENCES defects(id) ON DELETE CASCADE,
    role TEXT NOT NULL CHECK(role IN ('representative','supporting')),
    observed_length_mm REAL NOT NULL,
    mutual_evidence INTEGER NOT NULL CHECK(mutual_evidence IN (0,1)),
    PRIMARY KEY (group_id, defect_id)
);
CREATE INDEX IF NOT EXISTS warp_members_defect ON warp_group_members(defect_id);
"""


def now():
    return time.time_ns() // 1_000_000


def identifier():
    return secrets.token_hex(9)


def pack(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(',', ':'))


def unpack(value):
    return json.loads(value)


def unpack_row(row, fields):
    result = dict(row)
    for field in fields:
        result[field] = unpack(result[field])
    return result


class Database:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.assets = self.root / 'photos'
        self.assets.mkdir(exist_ok=True)
        self.path = self.root / 'workbench.sqlite3'
        db = self.connect()
        try:
            db.execute('PRAGMA journal_mode=WAL')
            db.executescript(SCHEMA)
        finally:
            db.close()

    def connect(self):
        db = sqlite3.connect(self.path, timeout=12, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA foreign_keys=ON')
        db.execute('PRAGMA busy_timeout=12000')
        return db

    @contextmanager
    def transaction(self, write=False):
        db = self.connect()
        try:
            db.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def status(self):
        return os.access(self.assets, os.W_OK) and self.path.is_file()


def get_roll(db, roll_id, editable=False):
    row = db.execute('SELECT * FROM rolls WHERE id=?', (roll_id,)).fetchone()
    if row is None:
        raise ClientError('Could not find this roll.', 404)
    roll = dict(row)
    if editable and roll['archived']:
        raise ClientError('Reopen the archived roll before changing its records.', 409)
    return roll


def get_photo(db, photo_id, roll_id=None):
    row = db.execute('SELECT * FROM photos WHERE id=?', (photo_id,)).fetchone()
    if row is None or (roll_id is not None and row['roll_id'] != roll_id):
        raise ClientError('Could not find this photograph on the roll.', 404)
    return dict(row)


def get_measurement(db, entry_id, roll_id=None, kind=None):
    row = db.execute('SELECT * FROM measurements WHERE id=?', (entry_id,)).fetchone()
    if row is None or (roll_id is not None and row['roll_id'] != roll_id):
        raise ClientError('Could not find this saved measurement.', 404)
    if kind is not None and row['kind'] != kind:
        raise ClientError('The selected measurement is from another inspection tool.', 409)
    return unpack_row(row, ('request', 'result'))


def get_calibration(db, photo_id):
    row = db.execute('SELECT * FROM calibrations WHERE photo_id=?', (photo_id,)).fetchone()
    return unpack_row(row, ('anchors', 'model')) if row else None


def get_defect(db, defect_id, roll_id=None):
    row = db.execute('SELECT * FROM defects WHERE id=?', (defect_id,)).fetchone()
    if row is None or (roll_id is not None and row['roll_id'] != roll_id):
        raise ClientError('Could not find this defect on the roll.', 404)
    return unpack_row(row, ('rect',))


def get_ticket(db, ticket_id, roll_id=None):
    row = db.execute('SELECT * FROM tickets WHERE id=?', (ticket_id,)).fetchone()
    if row is None or (roll_id is not None and row['roll_id'] != roll_id):
        raise ClientError('Could not find this cut ticket.', 404)
    return dict(row)


def get_proof(db, proof_id, roll_id=None):
    row = db.execute('SELECT * FROM proofs WHERE id=?', (proof_id,)).fetchone()
    if row is None or (roll_id is not None and row['roll_id'] != roll_id):
        raise ClientError('Could not find this proof.', 404)
    return unpack_row(row, ('snapshot',))


def check_revision(row, request):
    revision = request.get('revision')
    if not isinstance(revision, int) or isinstance(revision, bool):
        raise ClientError('An existing record revision is required.')
    if revision != row['revision']:
        raise ClientError('The record changed. Reload it and try again.', 409)


def log_event(db, roll_id, subject_id, action, detail=None):
    db.execute(
        'INSERT INTO events(roll_id,subject_id,action,detail,created) VALUES(?,?,?,?,?)',
        (roll_id, subject_id, action, pack(detail or {}), now()),
    )


def roll_values(request):
    return {
        'code': required_text(request.get('code'), 'Roll code', 40),
        'mill': required_text(request.get('mill'), 'Mill or supplier', 100, optional=True),
        'fabric': required_text(request.get('fabric'), 'Fabric', 100),
        'color': required_text(request.get('color'), 'Colourway', 100, optional=True),
        'length_mm': bounded_number(request.get('length_mm'), 'Roll length', 10, 1_000_000),
        'width_mm': bounded_number(request.get('width_mm'), 'Roll width', 10, 10_000),
        'notes': required_text(request.get('notes'), 'Roll notes', 1200, optional=True),
    }


def add_roll(db, request):
    values = roll_values(request)
    roll_id = identifier()
    try:
        db.execute(
            '''INSERT INTO rolls(id,code,mill,fabric,color,length_mm,width_mm,notes,created)
               VALUES(:id,:code,:mill,:fabric,:color,:length_mm,:width_mm,:notes,:created)''',
            dict(values, id=roll_id, created=now()),
        )
    except sqlite3.IntegrityError as error:
        if 'rolls.code' in str(error):
            raise ClientError('A roll with that code already exists.', 409) from error
        raise
    log_event(db, roll_id, roll_id, 'roll-created', {'code': values['code']})
    return get_roll(db, roll_id)


def update_roll(db, roll_id, request):
    roll = get_roll(db, roll_id, editable=True)
    check_revision(roll, request)
    values = roll_values(request)
    latest_position = db.execute(
        '''SELECT MAX(position) FROM (
           SELECT origin_mm AS position FROM photos WHERE roll_id=?
           UNION ALL SELECT end_mm FROM tickets WHERE roll_id=? AND state!='void'
           UNION ALL SELECT roll_end FROM defects WHERE roll_id=? AND state!='dismissed'
        )''',
        (roll_id, roll_id, roll_id),
    ).fetchone()[0]
    if latest_position is not None and latest_position > values['length_mm']:
        raise ClientError('The new length excludes a recorded roll position.', 409)
    try:
        db.execute(
            '''UPDATE rolls SET code=:code,mill=:mill,fabric=:fabric,color=:color,
                       length_mm=:length_mm,width_mm=:width_mm,notes=:notes,revision=revision+1
               WHERE id=:id''',
            dict(values, id=roll_id),
        )
    except sqlite3.IntegrityError as error:
        if 'rolls.code' in str(error):
            raise ClientError('A roll with that code already exists.', 409) from error
        raise
    log_event(db, roll_id, roll_id, 'roll-updated', {'code': values['code']})
    return get_roll(db, roll_id)


def set_roll_archived(db, roll_id, request):
    roll = get_roll(db, roll_id)
    check_revision(roll, request)
    archived = request.get('archived')
    if not isinstance(archived, bool):
        raise ClientError('Specify whether to archive or reopen the roll.')
    if archived == bool(roll['archived']):
        return roll
    if archived and db.execute(
        "SELECT 1 FROM tickets WHERE roll_id=? AND state='held' LIMIT 1", (roll_id,)
    ).fetchone():
        raise ClientError('Release or cancel held cuts before archiving the roll.', 409)
    db.execute(
        'UPDATE rolls SET archived=?,revision=revision+1 WHERE id=?',
        (int(archived), roll_id),
    )
    log_event(db, roll_id, roll_id, 'roll-archived' if archived else 'roll-reopened')
    return get_roll(db, roll_id)


def roll_listing(db, query='', archived=False):
    query = required_text(query, 'Search', 100, optional=True)
    escaped = query.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
    needle = f'%{escaped}%'
    rows = db.execute(
        """SELECT r.*,
           (SELECT COUNT(*) FROM photos p WHERE p.roll_id=r.id) AS photo_count,
           (SELECT COUNT(*) FROM defects d WHERE d.roll_id=r.id AND d.state='confirmed') AS confirmed_count,
           (SELECT COUNT(*) FROM tickets t WHERE t.roll_id=r.id AND t.state='held') AS held_count
           FROM rolls r
           WHERE (? OR NOT r.archived) AND (
                r.code LIKE ? ESCAPE '\\' OR r.fabric LIKE ? ESCAPE '\\'
                OR r.color LIKE ? ESCAPE '\\' OR r.mill LIKE ? ESCAPE '\\')
           ORDER BY r.archived, r.created DESC, r.id DESC LIMIT 200""",
        (archived, needle, needle, needle, needle),
    )
    return [dict(row) for row in rows]


def list_photos(db, roll_id):
    rows = db.execute(
        '''SELECT p.*,c.revision AS calibration_revision
           FROM photos p LEFT JOIN calibrations c ON c.photo_id=p.id
           WHERE p.roll_id=? ORDER BY p.origin_mm,p.lane,p.created,p.id''',
        (roll_id,),
    )
    return [dict(row) for row in rows]


def list_measurements(db, roll_id, kind=None, photo_id=None):
    rows = db.execute(
        '''SELECT m.*,p.label AS photo_label,q.label AS other_label
           FROM measurements m JOIN photos p ON p.id=m.photo_id
           LEFT JOIN photos q ON q.id=m.other_id
           WHERE m.roll_id=? AND (? IS NULL OR m.kind=?) AND (? IS NULL OR m.photo_id=?)
           ORDER BY m.created DESC,m.id DESC LIMIT 300''',
        (roll_id, kind, kind, photo_id, photo_id),
    )
    return [unpack_row(row, ('request', 'result')) for row in rows]


def save_measurement(db, roll, photo, other, kind, request, result):
    entry_id = identifier()
    label = required_text(request.get('label'), 'Measurement label', 100, optional=True)
    label = label or kind.replace('-', ' ').title()
    db.execute(
        '''INSERT INTO measurements(id,roll_id,kind,photo_id,other_id,label,request,result,created)
           VALUES(?,?,?,?,?,?,?,?,?)''',
        (
            entry_id, roll['id'], kind, photo['id'], other['id'] if other else None,
            label, pack(request), pack(result), now(),
        ),
    )
    log_event(
        db, roll['id'], entry_id, 'measurement-saved',
        {'kind': kind, 'photo_id': photo['id'], 'label': label},
    )
    return get_measurement(db, entry_id, roll['id'])


def delete_measurement(db, roll_id, entry_id, request):
    entry = get_measurement(db, entry_id, roll_id)
    check_revision(entry, request)
    if db.execute(
        "SELECT 1 FROM tickets WHERE pattern_id=? AND state IN ('held','issued') LIMIT 1",
        (entry_id,),
    ).fetchone():
        raise ClientError('This measurement is used by a held or issued cut.', 409)
    db.execute('DELETE FROM measurements WHERE id=?', (entry_id,))
    log_event(db, roll_id, entry_id, 'measurement-deleted', {'label': entry['label']})


def list_defects(db, roll_id, state=None):
    rows = db.execute(
        '''SELECT d.*,p.label AS photo_label FROM defects d JOIN photos p ON p.id=d.photo_id
           WHERE d.roll_id=? AND (? IS NULL OR d.state=?) ORDER BY d.roll_start,d.created,d.id''',
        (roll_id, state, state),
    )
    return [unpack_row(row, ('rect',)) for row in rows]


def list_tickets(db, roll_id):
    rows = db.execute(
        '''SELECT t.*,m.label AS pattern_label FROM tickets t LEFT JOIN measurements m ON m.id=t.pattern_id
           WHERE t.roll_id=? ORDER BY t.start_mm,t.created,t.id''',
        (roll_id,),
    )
    return [dict(row) for row in rows]


def list_proofs(db, roll_id):
    rows = db.execute(
        'SELECT id,roll_id,label,created FROM proofs WHERE roll_id=? ORDER BY created DESC,id DESC LIMIT 100',
        (roll_id,),
    )
    return [dict(row) for row in rows]


def history_since(db, roll_id, after=None):
    if after is None:
        selected = db.execute(
            'SELECT * FROM events WHERE roll_id=? ORDER BY sequence DESC LIMIT 100',
            (roll_id,),
        )
        return [unpack_row(row, ('detail',)) for row in selected]
    selected = db.execute(
        'SELECT * FROM events WHERE roll_id=? AND sequence>? ORDER BY sequence LIMIT 100',
        (roll_id, after),
    )
    return [unpack_row(row, ('detail',)) for row in selected]


def photo_dependencies(db, photo_id):
    proof_count = db.execute(
        '''SELECT COUNT(*) FROM proofs p,json_each(p.snapshot,'$.photos') item
           WHERE json_extract(item.value,'$.id')=?''',
        (photo_id,),
    ).fetchone()[0]
    inspection_count = db.execute(
        'SELECT COUNT(*) FROM measurements WHERE photo_id=? OR other_id=?',
        (photo_id, photo_id),
    ).fetchone()[0]
    defect_count = db.execute(
        'SELECT COUNT(*) FROM defects WHERE photo_id=?', (photo_id,)
    ).fetchone()[0]
    return {'proofs': proof_count, 'measurements': inspection_count, 'defects': defect_count}


def get_warp_group(db, group_id, roll_id=None):
    row = db.execute('SELECT * FROM warp_groups WHERE id=?', (group_id,)).fetchone()
    if row is None or (roll_id is not None and row['roll_id'] != roll_id):
        raise ClientError('Could not find this warp group.', 404)
    return dict(row)

def list_warp_groups(db, roll_id, active_only=True):
    query = 'SELECT * FROM warp_groups WHERE roll_id=?'
    if active_only:
        query += " AND state='active'"
    rows = db.execute(query + ' ORDER BY observed_start,id', (roll_id,)).fetchall()
    groups = []
    for row in rows:
        group = dict(row)
        members = db.execute(
            'SELECT * FROM warp_group_members WHERE group_id=? ORDER BY role,defect_id',
            (group['id'],),
        ).fetchall()
        group['members'] = [dict(item) for item in members]
        groups.append(group)
    return groups


def active_warp_member_map(db, roll_id):
    rows = db.execute(
        '''SELECT m.defect_id,m.group_id,g.state
           FROM warp_group_members m JOIN warp_groups g ON g.id=m.group_id
           WHERE g.roll_id=? AND g.state='active' ''',
        (roll_id,),
    ).fetchall()
    return {row['defect_id']: row['group_id'] for row in rows}


def replace_warp_groups(db, roll_id, groups, stamp):
    previous = db.execute(
        'SELECT COALESCE(MAX(revision),0) AS revision FROM warp_groups WHERE roll_id=?',
        (roll_id,),
    ).fetchone()['revision']
    next_revision = previous + 1
    db.execute("UPDATE warp_groups SET state='superseded',updated=? WHERE roll_id=? AND state='active'",
               (stamp, roll_id))
    saved = []
    for group in groups:
        group_id = identifier()
        db.execute(
            '''INSERT INTO warp_groups(id,roll_id,label,policy,basis,state,member_count,observed_start,
                       observed_end,observed_length_mm,representative_defect,created,updated,revision)
               VALUES(?,?,?,?,?,'active',?,?,?,?,?,?,?,?)''',
            (group_id, roll_id, group['label'], group['policy'], group['basis'],
             group['member_count'], group['observed_start'], group['observed_end'],
             group['observed_length_mm'], group['representative_defect'], stamp, stamp, next_revision),
        )
        for member in group['members']:
            db.execute(
                '''INSERT INTO warp_group_members(group_id,defect_id,role,observed_length_mm,mutual_evidence)
                   VALUES(?,?,?,?,?)''',
                (group_id, member['defect_id'], member['role'], member['observed_length_mm'],
                 int(member['mutual_evidence'])),
            )
        saved.append(next(item for item in list_warp_groups(db, roll_id) if item['id'] == group_id))
    log_event(db, roll_id, roll_id, 'warp-groups-adopted', {
        'policy': groups[0]['policy'] if groups else None, 'group_count': len(groups),
        'revision': next_revision,
    })
    return saved, next_revision
