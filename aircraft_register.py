"""Persistent Remote ID claims and detection summaries."""
import re
import secrets

CLASSES = ('new', 'returning', 'known', 'own')
SCHEMA = """
CREATE TABLE IF NOT EXISTS aircraft(
    id TEXT PRIMARY KEY, id_type INTEGER, serial TEXT,
    name TEXT NOT NULL DEFAULT '', notes TEXT NOT NULL DEFAULT '',
    profile_class TEXT CHECK(profile_class IN ('known','own')),
    notify_detected INTEGER, notify_airborne INTEGER,
    UNIQUE(id_type, serial)
);
CREATE UNIQUE INDEX IF NOT EXISTS aircraft_legacy
    ON aircraft(serial) WHERE id_type IS NULL AND serial IS NOT NULL;
CREATE TABLE IF NOT EXISTS aircraft_aliases(
    alias TEXT NOT NULL, aircraft_id TEXT NOT NULL REFERENCES aircraft(id),
    first_seen TEXT NOT NULL, last_seen TEXT NOT NULL,
    PRIMARY KEY(alias, aircraft_id)
);
CREATE TABLE IF NOT EXISTS aircraft_detections(
    id TEXT PRIMARY KEY, aircraft_id TEXT REFERENCES aircraft(id),
    first_seen TEXT NOT NULL, last_seen TEXT NOT NULL,
    identity_match TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS aircraft_detection_profile
    ON aircraft_detections(aircraft_id, first_seen, id);
CREATE TABLE IF NOT EXISTS aircraft_airborne(
    id TEXT PRIMARY KEY, detection_id TEXT NOT NULL REFERENCES aircraft_detections(id),
    started_at TEXT NOT NULL, ended_at TEXT, end_reason TEXT
);
CREATE INDEX IF NOT EXISTS aircraft_airborne_detection ON aircraft_airborne(detection_id);
CREATE TRIGGER IF NOT EXISTS register_airborne_start AFTER INSERT ON airborne_flights
BEGIN
    INSERT INTO aircraft_airborne VALUES(NEW.id,NEW.detection_id,NEW.started_at,NEW.ended_at,NEW.end_reason);
END;
CREATE TRIGGER IF NOT EXISTS register_airborne_end AFTER UPDATE OF ended_at,end_reason ON airborne_flights
BEGIN
    UPDATE aircraft_airborne SET ended_at=NEW.ended_at,end_reason=NEW.end_reason WHERE id=NEW.id;
END;
CREATE TABLE IF NOT EXISTS aircraft_notification_defaults(
    classification TEXT PRIMARY KEY, detected INTEGER NOT NULL, airborne INTEGER NOT NULL
);
"""


def migrate(db):
    db.executescript(SCHEMA)
    with db:
        db.executemany('INSERT OR IGNORE INTO aircraft_notification_defaults VALUES(?,1,1)',
                       [(classification,) for classification in CLASSES])
        rows = db.execute("""
            SELECT f.* FROM flights f LEFT JOIN aircraft_detections d ON d.id=f.id
            WHERE d.id IS NULL ORDER BY f.first_seen,f.id
        """).fetchall()
        # Resolve reported IDs first so historical shared hashes remain ambiguous.
        for row in sorted(rows, key=lambda row: not bool(row['uas_id'])):
            alias = row['track_key'] if re.fullmatch(
                r'.+:[0-9a-f]{32}', row['track_key']) else None
            observe(db, row['id'], row['first_seen'], row['last_seen'], alias, row['uas_id'], None)
        db.execute("""
            INSERT OR IGNORE INTO aircraft_airborne
            SELECT id,detection_id,started_at,ended_at,end_reason FROM airborne_flights
        """)


def create(db, serial=None, id_type=None):
    aircraft_id = secrets.token_hex(12)
    db.execute('INSERT INTO aircraft(id,serial,id_type) VALUES(?,?,?)',
               (aircraft_id, serial, id_type))
    return aircraft_id


def reported_aircraft(db, serial, id_type):
    row = db.execute('SELECT id FROM aircraft WHERE serial=? AND id_type IS ?',
                     (serial, id_type)).fetchone()
    if row:
        return row['id']
    if id_type in (None, 1):
        fallback = 1 if id_type is None else None
        row = db.execute('SELECT id FROM aircraft WHERE serial=? AND id_type IS ?',
                         (serial, fallback)).fetchone()
        if row:
            if id_type == 1:
                db.execute('UPDATE aircraft SET id_type=1 WHERE id=?', (row['id'],))
            return row['id']
    return None


def observe(db, detection_id, first_seen, last_seen, alias, serial, id_type):
    current = db.execute("""
        SELECT d.*,a.serial FROM aircraft_detections d LEFT JOIN aircraft a ON a.id=d.aircraft_id
        WHERE d.id=?
    """, (detection_id,)).fetchone()
    aliases = db.execute("""
        SELECT a.id,a.serial FROM aircraft_aliases m JOIN aircraft a ON a.id=m.aircraft_id
        WHERE m.alias=?
    """, (alias,)).fetchall() if alias else []
    if serial:
        aircraft_id = reported_aircraft(db, serial, id_type)
        if not aircraft_id and len(aliases) == 1 and aliases[0]['serial'] is None:
            aircraft_id = aliases[0]['id']
            db.execute('UPDATE aircraft SET serial=?,id_type=? WHERE id=?',
                       (serial, id_type, aircraft_id))
        aircraft_id = aircraft_id or create(db, serial, id_type)
        # Discard an empty provisional profile only when its sole observation
        # is this still-active detection and the profile was never edited.
        if current and current['aircraft_id'] != aircraft_id and current['serial'] is None:
            previous = current['aircraft_id']
            provisional = db.execute("""
                SELECT 1 FROM aircraft a WHERE id=? AND name='' AND notes=''
                AND profile_class IS NULL AND notify_detected IS NULL AND notify_airborne IS NULL
                AND (SELECT count(*) FROM aircraft_detections WHERE aircraft_id=a.id)=1
            """, (previous,)).fetchone()
            if provisional:
                db.execute('UPDATE aircraft_detections SET aircraft_id=? WHERE id=?',
                           (aircraft_id, detection_id))
                db.execute('DELETE FROM aircraft_aliases WHERE aircraft_id=?', (previous,))
                db.execute('DELETE FROM aircraft WHERE id=?', (previous,))
                aliases = [row for row in aliases if row['id'] != previous]
        match = 'conflict' if any(row['id'] != aircraft_id for row in aliases) else 'reported'
        if alias:
            record_alias(db, alias, aircraft_id, first_seen, last_seen)
    elif current and current['identity_match'] in ('reported', 'conflict') and current['aircraft_id']:
        aircraft_id, match = current['aircraft_id'], current['identity_match']
        if alias:
            record_alias(db, alias, aircraft_id, first_seen, last_seen)
    elif len(aliases) > 1:
        aircraft_id, match = None, 'conflict'
    elif aliases:
        aircraft_id, match = aliases[0]['id'], 'provisional'
        record_alias(db, alias, aircraft_id, first_seen, last_seen)
    else:
        aircraft_id, match = create(db), 'provisional'
        if alias:
            record_alias(db, alias, aircraft_id, first_seen, last_seen)
    db.execute("""
        INSERT INTO aircraft_detections VALUES(?,?,?,?,?)
        ON CONFLICT(id) DO UPDATE SET aircraft_id=excluded.aircraft_id,
            last_seen=max(last_seen,excluded.last_seen),identity_match=excluded.identity_match
    """, (detection_id, aircraft_id, first_seen, last_seen, match))


def record_alias(db, alias, aircraft_id, first_seen, last_seen):
    db.execute("""
        INSERT INTO aircraft_aliases VALUES(?,?,?,?)
        ON CONFLICT(alias,aircraft_id) DO UPDATE SET
        first_seen=min(first_seen,excluded.first_seen),last_seen=max(last_seen,excluded.last_seen)
    """, (alias, aircraft_id, first_seen, last_seen))


DETECTION_DETAILS = """
SELECT d.aircraft_id,d.identity_match,a.serial AS reported_serial,a.id_type AS reported_id_type,
    a.name AS aircraft_name,a.notify_detected,a.notify_airborne,
    CASE WHEN a.profile_class IS NOT NULL THEN a.profile_class
         WHEN d.aircraft_id IS NULL THEN 'unresolved'
         WHEN EXISTS(SELECT 1 FROM aircraft_detections prior WHERE prior.aircraft_id=d.aircraft_id
             AND (prior.first_seen,prior.id)<(d.first_seen,d.id)) THEN 'returning'
         ELSE 'new' END AS classification,
    (SELECT count(*) FROM aircraft_detections p WHERE p.aircraft_id=d.aircraft_id
        AND (p.first_seen,p.id)<(d.first_seen,d.id)) AS prior_detections,
    (SELECT max(p.last_seen) FROM aircraft_detections p WHERE p.aircraft_id=d.aircraft_id
        AND (p.first_seen,p.id)<(d.first_seen,d.id)) AS previously_seen,
    (SELECT count(*) FROM aircraft_airborne p JOIN aircraft_detections pd ON pd.id=p.detection_id
        WHERE pd.aircraft_id=d.aircraft_id) AS aircraft_flight_count
FROM aircraft_detections d LEFT JOIN aircraft a ON a.id=d.aircraft_id
"""


def details(db, detection_id):
    row = db.execute(DETECTION_DETAILS + ' WHERE d.id=?', (detection_id,)).fetchone()
    return dict(row) if row else {}


PROFILE_LIST = """
SELECT a.id,a.serial,a.id_type,a.name,a.profile_class,a.notify_detected,a.notify_airborne,
    (SELECT count(*) FROM aircraft_detections WHERE aircraft_id=a.id) AS detections,
    (SELECT min(first_seen) FROM aircraft_detections WHERE aircraft_id=a.id) AS first_seen,
    (SELECT max(last_seen) FROM aircraft_detections WHERE aircraft_id=a.id) AS last_seen,
    (SELECT count(*) FROM aircraft_airborne f JOIN aircraft_detections d ON d.id=f.detection_id
        WHERE d.aircraft_id=a.id) AS flights,
    (SELECT coalesce(sum(max(0,unixepoch(f.ended_at)-unixepoch(f.started_at))),0)
        FROM aircraft_airborne f JOIN aircraft_detections d ON d.id=f.detection_id
        WHERE d.aircraft_id=a.id) AS observed_flight_seconds,
    (SELECT count(*) FROM aircraft_aliases WHERE aircraft_id=a.id) AS aliases,
    EXISTS(SELECT 1 FROM aircraft_aliases m JOIN aircraft_aliases other
        ON m.alias=other.alias AND m.aircraft_id<>other.aircraft_id WHERE m.aircraft_id=a.id) AS conflict
FROM aircraft a
"""
