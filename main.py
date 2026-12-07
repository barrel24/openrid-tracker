#!/usr/bin/env python3
"""Passive Remote ID receiver dashboard. Stores aircraft telemetry and broadcast operator identifiers."""
from __future__ import annotations
import asyncio, csv, hashlib, hmac, io, json, math, os, secrets, sqlite3, threading, time
from xml.sax.saxutils import escape as xml_escape
from contextlib import asynccontextmanager
from datetime import datetime, timezone, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from typing import Any, Literal
from functools import wraps
import re
import aircraft_register as register
from session_security import BoundedRequestBody, Sessions, validate_credentials
from fastapi import FastAPI, HTTPException, Request, Response, Depends
from fastapi.responses import HTMLResponse, StreamingResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

ROOT=Path(__file__).resolve().parent
DB=Path(os.getenv('DRONE_DB','/var/lib/drone-tracker/drone-tracker.sqlite3'))
DATA=DB.parent
SECRET=os.environ['DRONE_SESSION_SECRET']
ADMIN_PASSWORD=os.environ['DRONE_ADMIN_PASSWORD']
validate_credentials(SECRET, ADMIN_PASSWORD)
sessions = Sessions(ADMIN_PASSWORD)
INSTALLATION = 'openrid-' + hmac.new(SECRET.encode(), b'mqtt-namespace', hashlib.sha256).hexdigest()[:16]
SHARE_POSITIONS = os.getenv('DRONE_MQTT_SHARE_POSITIONS') == '1'
COLLECT_OPERATOR_IDS = os.getenv('DRONE_COLLECT_OPERATOR_IDS') == '1'
TIMEZONE_NAME = os.getenv('DRONE_TIMEZONE','UTC')
try:
    DISPLAY_TIMEZONE = timezone.utc if TIMEZONE_NAME == 'UTC' else ZoneInfo(TIMEZONE_NAME)
except (ValueError, ZoneInfoNotFoundError) as exc:
    raise RuntimeError('Set DRONE_TIMEZONE to UTC or an installed IANA time zone') from exc


def mqtt_topic(cfg):
    prefix = cfg.get('topic','drone-tracker')
    if not valid_topic_prefix(prefix):
        raise ValueError('Invalid MQTT topic prefix')
    return f'{prefix}/{INSTALLATION}'


def valid_topic_prefix(value):
    return isinstance(value,str) and len(value)<=80 and bool(
        re.fullmatch(r'[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)*',value)
    ) and value.split('/')[0] != 'homeassistant' 
SERIAL_DEVICE=os.getenv('DRONE_SERIAL_DEVICE','/dev/ttyUSB0')
BAUD=int(os.getenv('DRONE_BAUD','115200'))
_conn: sqlite3.Connection|None=None
_lock=threading.RLock(); _serial_status={'connected':False,'last_seen':None,'error':'Waiting for receiver','device':SERIAL_DEVICE}
_mqtt=None; _last_ha_discovery=0.0
_mqtt_stop=threading.Event()
_mqtt_wake=threading.Event()
_mqtt_worker_thread=None
_last_mqtt_status=0.0

def database_locked(fn):
    @wraps(fn)
    def call(*args, **kwargs):
        with _lock:
            return fn(*args, **kwargs)
    return call


@database_locked
def db():
    global _conn
    if _conn is None:
        DATA.mkdir(parents=True,exist_ok=True)
        _conn=sqlite3.connect(DB,check_same_thread=False); _conn.row_factory=sqlite3.Row
        _conn.execute('PRAGMA journal_mode=WAL'); _conn.execute('PRAGMA foreign_keys=ON')
        _conn.executescript('''
        CREATE TABLE IF NOT EXISTS receivers(id TEXT PRIMARY KEY,name TEXT NOT NULL,lat REAL,lon REAL,enabled INTEGER NOT NULL DEFAULT 1,created_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS flights(id TEXT PRIMARY KEY,track_key TEXT NOT NULL,uas_id TEXT,receiver_id TEXT NOT NULL,protocol TEXT,first_seen TEXT NOT NULL,last_seen TEXT NOT NULL,ended_at TEXT,verified INTEGER NOT NULL DEFAULT 0);
        CREATE INDEX IF NOT EXISTS flights_track ON flights(track_key,last_seen);
        CREATE TABLE IF NOT EXISTS points(id INTEGER PRIMARY KEY AUTOINCREMENT,flight_id TEXT NOT NULL REFERENCES flights(id) ON DELETE CASCADE,ts TEXT NOT NULL,lat REAL,lon REAL,alt_geo REAL,height_agl REAL,speed REAL,vspeed REAL,heading REAL,rssi INTEGER,source TEXT);
        CREATE INDEX IF NOT EXISTS points_flight_ts ON points(flight_id,ts);
        CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY,value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY AUTOINCREMENT,ts TEXT NOT NULL,kind TEXT NOT NULL,detail TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS flight_notification_ledger(flight_id TEXT PRIMARY KEY,first_seen TEXT NOT NULL,published INTEGER NOT NULL DEFAULT 1);
        INSERT OR IGNORE INTO flight_notification_ledger(flight_id,first_seen,published) SELECT id,first_seen,1 FROM flights;
        ''')
        _conn.executescript("""
        CREATE TABLE IF NOT EXISTS airborne_flights(
            id TEXT PRIMARY KEY,
            detection_id TEXT NOT NULL
                REFERENCES flights(id) ON DELETE CASCADE,
            started_at TEXT NOT NULL,
            ended_at TEXT,
            end_reason TEXT
        );
        CREATE UNIQUE INDEX IF NOT EXISTS airborne_open
            ON airborne_flights(detection_id)
            WHERE ended_at IS NULL;
        CREATE TABLE IF NOT EXISTS notification_outbox(
            id TEXT PRIMARY KEY,
            detection_id TEXT NOT NULL
                REFERENCES flights(id) ON DELETE CASCADE,
            kind TEXT NOT NULL,
            created_at TEXT NOT NULL,
            published INTEGER NOT NULL DEFAULT 0
        );
        """)
        columns = {
            r['name'] for r in
            _conn.execute("PRAGMA table_info(flights)")
        }
        for name, kind in (
            ('latest_rssi', 'INTEGER'),
            ('operational_status', 'INTEGER'),
            ('status_updated_at', 'TEXT'),
            ('latest_altitude', 'REAL'),
            ('latest_speed', 'REAL'),
            ('latest_height', 'REAL'),
            ('latest_height_reference', 'TEXT'),
            ('latest_heading', 'REAL'),
            ('position_available', 'INTEGER'),
            ('operator_id', 'TEXT'),
            ('operator_id_updated_at', 'TEXT')
        ):
            if name not in columns:
                _conn.execute(
                    f"ALTER TABLE flights ADD COLUMN {name} {kind}"
                )
        if 'height_reference' not in {r['name'] for r in _conn.execute('PRAGMA table_info(points)')}:
            _conn.execute('ALTER TABLE points ADD COLUMN height_reference TEXT')
        _conn.execute("INSERT OR IGNORE INTO receivers VALUES('receiver-1','ESP32 receiver',NULL,NULL,1,?)",(iso(),)); _conn.commit()
        register.migrate(_conn)
        mqtt_settings = _conn.execute("SELECT value FROM settings WHERE key='mqtt'").fetchone()
        if mqtt_settings:
            config = json.loads(mqtt_settings['value'])
            if 'password' in config:
                del config['password']
                with _conn:
                    _conn.execute("UPDATE settings SET value=? WHERE key='mqtt'",(json.dumps(config),))
    return _conn
def iso(): return datetime.now(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00','Z')
def commit(): db().commit()
@database_locked
def setting(k,default=None):
    row=db().execute('SELECT value FROM settings WHERE key=?',(k,)).fetchone()
    if not row: return default
    try:return json.loads(row['value'])
    except:return default
@database_locked
def set_setting(k,v): db().execute('INSERT OR REPLACE INTO settings VALUES(?,?)',(k,json.dumps(v))); commit()
def clean_float(v):
    try:
        n=float(v); return n if math.isfinite(n) else None
    except (ValueError,TypeError): return None
def valid_coord(lat,lon):
    return (
        lat is not None and lon is not None
        and -90 <= lat <= 90
        and -180 <= lon <= 180
        and (lat != 0 or lon != 0)
    )
def flatten(obj):
    stack = [(obj,0)]
    visited = 0
    while stack and visited < 256:
        value,depth = stack.pop()
        visited += 1
        if depth > 8:
            continue
        if isinstance(value,list):
            stack.extend((part,depth+1) for part in reversed(value[:64]))
        elif isinstance(value,dict):
            if value.get('type') in ('packed','messages','batch'):
                stack.extend((value[k],depth+1) for k in ('payload','items','data','messages') if k in value)
            else:
                yield value
def update_airborne_state(c,fid,status,now):
    if status not in (1,2):
        return
    active=c.execute(
        "SELECT id FROM airborne_flights "
        "WHERE detection_id=? AND ended_at IS NULL",
        (fid,)
    ).fetchone()

    if status==2 and not active:
        aid=secrets.token_hex(12)
        c.execute(
            "INSERT INTO airborne_flights "
            "(id,detection_id,started_at) VALUES(?,?,?)",
            (aid,fid,now)
        )
        c.execute(
            "INSERT INTO notification_outbox "
            "(id,detection_id,kind,created_at) VALUES(?,?,?,?)",
            (aid,fid,'airborne',now)
        )
    elif status==1 and active:
        c.execute(
            "UPDATE airborne_flights "
            "SET ended_at=?,end_reason='landed' WHERE id=?",
            (now,active['id'])
        )

def expire_detections(c):
    cutoff=(datetime.now(timezone.utc)-
        timedelta(minutes=3)).isoformat(
        timespec='milliseconds').replace('+00:00','Z')
    c.execute("""
        UPDATE airborne_flights
        SET ended_at=(
            SELECT last_seen FROM flights
            WHERE flights.id=airborne_flights.detection_id
        ), end_reason='signal_lost'
        WHERE ended_at IS NULL AND detection_id IN (
            SELECT id FROM flights WHERE last_seen<?
        )
    """,(cutoff,))
    c.execute("""
        UPDATE flights SET ended_at=last_seen
        WHERE ended_at IS NULL AND last_seen<?
    """,(cutoff,))

def ingest(obj,receiver='receiver-1'):
    """Ingest one parsed JSON object. Never persist system messages, operator locations, self_id or raw payloads."""
    with _lock:
        with db():
            return ingest_locked(obj,receiver)

def ingest_locked(obj,receiver):
    c=db(); now=iso(); result=[]
    expire_detections(c)
    for m in flatten(obj):
        typ=str(m.get('type','')).lower()
        if typ == 'operator_id':
            if not COLLECT_OPERATOR_IDS:
                continue
            op = m.get('op_id')
            mac = str(m.get('mac','')).strip().lower()
            if not isinstance(op,str) or not mac:
                continue
            op = op.strip()
            if not 1 <= len(op) <= 20:
                continue
            if not all(32 <= ord(ch) <= 126 for ch in op):
                continue
            if op.lower() in ('unknown','none','null','n/a'):
                continue
            mac_key = hmac.new(
                SECRET.encode(),
                (receiver+':'+mac).encode(),
                hashlib.sha256
            ).hexdigest()[:32]
            track = (receiver+':'+mac_key)[:160]
            matches = c.execute(
                "SELECT id FROM flights WHERE track_key=? "
                "AND ended_at IS NULL",
                (track,)
            ).fetchall()
            if len(matches) == 1:
                c.execute(
                    "UPDATE flights SET operator_id=?, "
                    "operator_id_updated_at=? WHERE id=?",
                    (op,now,matches[0]['id'])
                )
            continue
        if typ in ('status','system','self_id'): continue
        if typ not in ('basic_id','location'): continue
        mac=str(m.get('mac','')).strip().lower()
        raw_uas = m.get('uas_id')
        uas = raw_uas.strip()[:80] if isinstance(raw_uas, str) else None
        if uas and uas.lower() in ('unknown','none','null','n/a'):
            uas = None
        if uas and not all(32 <= ord(ch) <= 126 for ch in uas):
            uas = None
        uas = uas or None

        # Reject messages containing no usable aircraft information.
        lat = clean_float(m.get('lat'))
        lon = clean_float(m.get('lon'))

        if typ == 'basic_id' and not uas:
            continue

        has_position = valid_coord(lat, lon)
        status = m.get('status')
        if type(status) is not int or status not in (0,1,2,3,4):
            status = None

        rssi = clean_float(m.get('rssi'))
        rssi = int(rssi) if rssi is not None and -127 <= rssi <= 0 else None

        # Positionless telemetry may update a known aircraft,
        # but must not create an unidentified detection.
        if typ == 'location' and not has_position and status is None:
            continue
        id_type = m.get('id_type')
        if isinstance(id_type,str) and id_type.isascii() and id_type.isdecimal() and len(id_type)<=3:
            id_type = int(id_type)
        if type(id_type) is not int or not 1<=id_type<=15:
            id_type = None
        # Keep the existing receiver-scoped alias and three-minute session window.
        if not mac and not uas: continue
        mac_key=hmac.new(SECRET.encode(),(receiver+':'+mac).encode(),hashlib.sha256).hexdigest()[:32] if mac else 'uas:'+hashlib.sha256(f'{id_type}:{uas}'.encode()).hexdigest()
        track=(receiver+':'+mac_key)[:160]
        candidates=c.execute("""
            SELECT f.*,a.id_type FROM flights f LEFT JOIN aircraft_detections d ON d.id=f.id
            LEFT JOIN aircraft a ON a.id=d.aircraft_id
            WHERE f.track_key=? AND f.ended_at IS NULL ORDER BY f.last_seen DESC
        """,(track,)).fetchall()
        identified=[row for row in candidates if row['uas_id']]
        unidentified=next((row for row in candidates if not row['uas_id']),None)
        if uas:
            compatible = [row for row in identified if row['uas_id']==uas and
                          (row['id_type']==id_type or {row['id_type'],id_type}=={None,1})]
            flight = compatible[0] if len(compatible)==1 else unidentified
        else:
            # Multiple active claims on one hash cannot safely share a location stream.
            flight = identified[0] if len(identified)==1 and not unidentified else unidentified
        if not flight and typ == 'location' and not has_position:
            continue
        if not flight:
            fid=secrets.token_hex(12)
            c.execute('INSERT INTO flights(id,track_key,uas_id,receiver_id,protocol,first_seen,last_seen) VALUES(?,?,?,?,?,?,?)',(fid,track,uas,receiver,str(m.get('proto',''))[:40] or None,now,now))
            c.execute('INSERT OR IGNORE INTO flight_notification_ledger(flight_id,first_seen,published) VALUES(?,?,0)',(fid,now))
        else:
            fid=flight['id']; c.execute('UPDATE flights SET last_seen=?,uas_id=COALESCE(?,uas_id),protocol=COALESCE(?,protocol) WHERE id=?',(now,uas,str(m.get('proto',''))[:40] or None,fid))
        register.observe(c, fid, flight['first_seen'] if flight else now, now,
                         track if mac else None, uas, id_type)
        if rssi is not None:
            c.execute(
                'UPDATE flights SET latest_rssi=? WHERE id=?',
                (rssi, fid)
            )

        if typ=='location':
            height_reference = m.get('height_reference')
            if height_reference not in ('takeoff','ground'):
                height_reference = None
            update_airborne_state(c,fid,status,now)
            c.execute(
                '''UPDATE flights SET
                    operational_status=COALESCE(?,operational_status),
                    status_updated_at=CASE WHEN ? IS NOT NULL
                        THEN ? ELSE status_updated_at END,
                    latest_altitude=?,
                    latest_speed=?,
                    latest_height=?,
                    latest_height_reference=?,
                    latest_heading=?,
                    position_available=?
                    WHERE id=?''',
                (
                    status, status, now,
                    clean_float(m.get('alt_geo')),
                    clean_float(m.get('speed')),
                    clean_float(m.get('height_agl')),
                    height_reference,
                    clean_float(m.get('heading')),
                    int(has_position), fid
                )
            )
            lat,lon=clean_float(m.get('lat')),clean_float(m.get('lon'))
            if valid_coord(lat,lon):
                c.execute('INSERT INTO points(flight_id,ts,lat,lon,alt_geo,height_agl,speed,vspeed,heading,rssi,source,height_reference) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                  (fid,now,lat,lon,clean_float(m.get('alt_geo')),clean_float(m.get('height_agl')),clean_float(m.get('speed')),clean_float(m.get('vspeed')),clean_float(m.get('heading')),rssi,str(m.get('proto',''))[:40] or None,height_reference))
            result.append(fid)
    return result

async def require_auth(req:Request):
    if not sessions.valid(req.cookies.get('drone_session')):
        raise HTTPException(401,'Authentication required')

class Login(BaseModel):
    password: str = Field(max_length=256)
class SettingsIn(BaseModel): receiver_name:str='ESP32 receiver'; receiver_lat:float|None=None; receiver_lon:float|None=None; rings_km:list[float]=Field(default_factory=lambda:[1,2,5]); mqtt_host:str=''; mqtt_port:int=8883; mqtt_user:str=''; mqtt_topic:str='drone-tracker'; retention_days:int=365
class ReceiverIn(BaseModel): id:str; name:str; lat:float|None=None; lon:float|None=None; enabled:bool=True

@asynccontextmanager
async def lifespan(app):
    global _mqtt_worker_thread
    db()
    _mqtt_stop.clear()
    _mqtt_worker_thread=threading.Thread(
        target=mqtt_worker,daemon=True,name='mqtt-worker'
    )
    _mqtt_worker_thread.start()
    threading.Thread(target=serial_worker,daemon=True,name='serial-reader').start()
    threading.Thread(target=retention_worker,daemon=True,name='retention').start()
    yield
    global _mqtt
    _mqtt_stop.set()
    _mqtt_wake.set()
    if _mqtt_worker_thread:
        _mqtt_worker_thread.join(timeout=10)
    if _mqtt:
        stop_mqtt(_mqtt, mqtt_topic(_mqtt_config))
app=FastAPI(title='Drone Detection and Tracking System',version='1.0.0',lifespan=lifespan,
            docs_url=None,redoc_url=None,openapi_url=None)
app.add_middleware(BoundedRequestBody)


import logging
from logging.handlers import RotatingFileHandler

def rid_diagnostic(obj):
    if os.getenv("DRONE_DIAGNOSTICS", "0") != "1": return
    try:
        logger = logging.getLogger("rid-diagnostics")
        if not logger.handlers:
            handler = RotatingFileHandler(
                DATA / "rid-diagnostics.log",
                maxBytes=1048576,
                backupCount=4
            )
            handler.setFormatter(logging.Formatter(
                "%(asctime)s %(message)s"
            ))
            logger.addHandler(handler)
            logger.setLevel(logging.INFO)
            logger.propagate = False

        for m in flatten(obj):
            typ = str(m.get("type", "")).lower()

            if typ not in ("basic_id", "location", "status"):
                continue

            if typ == "status":
                logger.info("Receiver status message")
                continue

            mac = str(m.get("mac", "")).strip().lower()
            lat = clean_float(m.get("lat"))
            lon = clean_float(m.get("lon"))

            record = {
                "type": typ,
                "proto": m.get("proto"),
                "source": hmac.new(
                    SECRET.encode(),
                    mac.encode(),
                    hashlib.sha256
                ).hexdigest()[:16] if mac else None,
                "rssi": m.get("rssi"),
                "uas_id_present": bool(m.get("uas_id")),
                "id_type": m.get("id_type"),
                "ua_type": m.get("ua_type"),
                "status": m.get("status"),
                "lat": lat,
                "lon": lon,
                "alt_geo": m.get("alt_geo"),
                "height_agl": m.get("height_agl"),
                "speed": m.get("speed"),
                "heading": m.get("heading"),
                "valid_position": valid_coord(lat, lon)
            }

            logger.info(json.dumps(record))

    except Exception:
        logging.getLogger("rid-diagnostics").exception(
            "Diagnostic logging failed"
        )


def serial_worker():
    while True:
        try:
            import serial
            with serial.Serial(SERIAL_DEVICE,BAUD,timeout=1) as ser:
                _serial_status.update(connected=True,error=None,device=SERIAL_DEVICE)
                while True:
                    raw=ser.read_until(b'\n',8193)
                    if not raw: continue
                    if not raw.endswith(b'\n') or len(raw)>8192:
                        _serial_status['error']='Oversized or incomplete serial line'
                        deadline=time.monotonic()+1
                        while not raw.endswith(b'\n') and time.monotonic()<deadline:
                            raw=ser.read_until(b'\n',8193)
                            if not raw:
                                break
                        if raw and not raw.endswith(b'\n'):
                            ser.reset_input_buffer()
                        continue
                    _serial_status['last_seen']=iso()
                    try:
                        obj = json.loads(raw.decode('utf-8','replace'))
                        rid_diagnostic(obj)
                        ingest(obj)
                    except (json.JSONDecodeError,UnicodeError):
                        _serial_status['error']='Invalid JSON line received'; continue
                    _serial_status['error']=None
                    _mqtt_wake.set()
        except Exception as e:
            _serial_status.update(connected=False,error=f'{type(e).__name__}: {e}')
            time.sleep(3)

def track_payload(row):
    payload=dict(row)
    payload['flight_id']=payload['id']
    payload.pop('notification_published',None)
    payload['new_flight']=False
    payload['position_available']=(
        valid_coord(payload.get('lat'),payload.get('lon'))
        and payload.get('position_available') != 0
    )
    if not payload['position_available']:
        payload['lat'] = None
        payload['lon'] = None
    payload['operational_state'] = {
        0:'unknown', 1:'grounded', 2:'airborne',
        3:'emergency', 4:'remote_id_failure'
    }.get(payload.get('operational_status'),'unknown')
    return payload

def mqtt_worker():
    while not _mqtt_stop.is_set():
        _mqtt_wake.clear()
        try:
            with _lock:
                expire_detections(db())
                commit()
            publish_latest()
        except Exception as e:
            print(f'MQTT worker error: {e}',flush=True)
        _mqtt_wake.wait(timeout=2)

_notification_inflight = {}


def publish_notification_events(client,topic):
    # Briefly defer detection notifications to allow
    # the initial operational status to arrive.
    cutoff=(datetime.now(timezone.utc)-
        timedelta(seconds=5)).isoformat(
        timespec='milliseconds').replace('+00:00','Z')
    fresh=(datetime.now(timezone.utc)-
        timedelta(minutes=3)).isoformat(
        timespec='milliseconds').replace('+00:00','Z')

    with _lock:
        c=db()
        pending=c.execute("""
            SELECT f.id,f.first_seen
            FROM flights f
            JOIN flight_notification_ledger n
                ON n.flight_id=f.id
            WHERE n.published=0
                AND f.ended_at IS NULL
                AND f.first_seen<=?
                AND f.last_seen>=?
        """,(cutoff,fresh)).fetchall()

        for r in pending:
            airborne=c.execute("""
                SELECT 1 FROM airborne_flights
                WHERE detection_id=?
            """,(r['id'],)).fetchone()

            if not airborne:
                c.execute("""
                    INSERT OR IGNORE INTO notification_outbox
                    (id,detection_id,kind,created_at)
                    VALUES(?,?,?,?)
                """,('detected-'+r['id'],r['id'],
                    'detected',iso()))

            c.execute("""
                UPDATE flight_notification_ledger
                SET published=1 WHERE flight_id=?
            """,(r['id'],))

        c.commit()

        events=c.execute("""
            SELECT n.*,f.uas_id,f.protocol,
                f.operator_id,
                f.latest_height AS height_agl,f.latest_height_reference AS height_reference,
                f.latest_rssi AS rssi,
                f.operational_status,
                f.position_available,
                p.lat,p.lon
            FROM notification_outbox n
            JOIN flights f ON f.id=n.detection_id
            LEFT JOIN points p ON p.id=(
                SELECT max(id) FROM points
                WHERE flight_id=f.id
            )
            WHERE n.published=0
                AND n.created_at>=?
            ORDER BY n.created_at
        """,(fresh,)).fetchall()

    live_ids = {row['id'] for row in events}
    for event_id in list(_notification_inflight):
        owner, _ = _notification_inflight[event_id]
        if owner is not client or event_id not in live_ids:
            del _notification_inflight[event_id]

    for row in events:
        pending_receipt = _notification_inflight.get(row['id'])
        if pending_receipt:
            _, info = pending_receipt
            if info.is_published():
                with _lock:
                    db().execute('UPDATE notification_outbox SET published=1 WHERE id=?',(row['id'],))
                    commit()
                del _notification_inflight[row['id']]
            continue
        with _lock:
            profile = register.details(db(),row['detection_id'])
            classification = profile.get('classification','unresolved')
            default_class = classification if classification in register.CLASSES else 'returning'
            allowed = profile.pop('notify_'+row['kind'], None)
            profile.pop('notify_detected',None)
            profile.pop('notify_airborne',None)
            defaults = db().execute('SELECT * FROM aircraft_notification_defaults WHERE classification=?',
                                    (default_class,)).fetchone()
            if not (defaults[row['kind']] if allowed is None else allowed):
                db().execute('UPDATE notification_outbox SET published=2 WHERE id=?',(row['id'],))
                commit()
                continue
        payload = {
            'event_id': row['id'],
            'kind': row['kind'],
            'classification': classification,
            'identity_match': profile.get('identity_match'),
            'title': f"{classification.title()} aircraft " + ('airborne' if row['kind']=='airborne' else 'detected'),
            'message': 'A Remote ID aircraft was reported by the receiver.',
            'tag': row['id'],
        }

        try:
            info=client.publish(
                topic+'/events/'+payload['kind'],
                json.dumps(payload),
                qos=1,retain=False
            )
            if info.rc!=0:
                continue
            # Paho owns retransmission while this client holds the QoS 1 message.
            _notification_inflight[payload['event_id']] = client,info
            if info.is_published():
                with _lock:
                    db().execute("""
                        UPDATE notification_outbox
                        SET published=1 WHERE id=?
                    """,(payload['event_id'],))
                    commit()
                del _notification_inflight[payload['event_id']]
        except Exception as e:
            print(f'Notification pending: {e}',flush=True)



_ha_map_discovery_at = 0.0

def publish_ha_map(client, topic):
    global _ha_map_discovery_at

    base = topic + '/map/live'

    if not _ha_map_discovery_at or (
        time.monotonic() - _ha_map_discovery_at > 300
    ):
        config = {
            'name': 'Live aircraft',
            'unique_id': INSTALLATION+'_live_aircraft',
            'icon': 'mdi:radar',
            'state_topic': base,
            'value_template': '{{ value_json.count }}',
            'json_attributes_topic': base,
            'availability_topic': topic + '/availability',
            'expire_after': 60,
            'device': {
                'identifiers': [INSTALLATION],
                'name': 'Drone Tracker'
            }
        }

        client.publish(
            f'homeassistant/sensor/{INSTALLATION}/live_aircraft/config',
            json.dumps(config),
            retain=True, qos=1
        )
        _ha_map_discovery_at = time.monotonic()

    cutoff = (
        datetime.now(timezone.utc) - timedelta(minutes=3)
    ).isoformat(timespec='milliseconds').replace('+00:00','Z')

    aircraft = []

    with _lock:
        c = db()
        rows = c.execute("""
            SELECT f.id, f.uas_id, f.protocol,
                   f.operational_status,
                   f.latest_rssi AS rssi,
                   f.latest_altitude AS altitude,
                   f.latest_height AS height_agl,
                   f.latest_height_reference AS height_reference,
                   f.operator_id,
                   f.latest_speed AS speed,
                   f.latest_heading AS heading,
                   f.last_seen,
                   p.lat, p.lon
            FROM flights f
            JOIN points p ON p.id=(
                SELECT max(id) FROM points
                WHERE flight_id=f.id
            )
            WHERE f.ended_at IS NULL
              AND f.last_seen>=?
              AND f.position_available=1
              AND p.ts>=?
            ORDER BY f.last_seen DESC
        """, (cutoff, cutoff)).fetchall()

        for row in rows if SHARE_POSITIONS else ():
            if not valid_coord(row['lat'], row['lon']):
                continue

            classification = register.details(c,row['id']).get('classification','unresolved')
            aircraft.append({'id':row['id'],'lat':row['lat'],'lon':row['lon'],
                             'classification':classification})

    client.publish(
        base,
        json.dumps({
            'count': len(rows),
            'aircraft': aircraft,
            'updated_at': iso()
        }),
        retain=False, qos=1
    )


_mqtt_config = None


def stop_mqtt(client,topic):
    try:
        if client.is_connected():
            info = client.publish(topic+'/availability','offline',retain=True,qos=1)
            info.wait_for_publish(timeout=3)
        client.disconnect()
    finally:
        client.loop_stop()


def publish_latest():
    global _mqtt,_mqtt_config,_last_ha_discovery,_last_mqtt_status,_ha_map_discovery_at
    cfg=setting('mqtt',{})
    if _mqtt is not None and _mqtt_config != cfg:
        stop_mqtt(_mqtt,mqtt_topic(_mqtt_config))
        _mqtt = None
    if not cfg.get('host'): return
    try:
        topic = mqtt_topic(cfg)
        import paho.mqtt.client as mqtt
        if _mqtt is None:
            client=mqtt.Client(mqtt.CallbackAPIVersion.VERSION2,client_id=INSTALLATION)
            if os.getenv('DRONE_MQTT_ALLOW_PLAINTEXT') != '1':
                client.tls_set(ca_certs=os.getenv('DRONE_MQTT_CA_FILE') or None)
            if cfg.get('user'):
                client.username_pw_set(cfg['user'],os.getenv('DRONE_MQTT_PASSWORD',''))
            client.will_set(topic+'/availability','offline',retain=True,qos=1)
            def connected(client,userdata,flags,reason,properties):
                global _last_mqtt_status,_last_ha_discovery,_ha_map_discovery_at
                _serial_status['mqtt_connected'] = reason == 0
                if reason != 0:
                    _serial_status['mqtt_error'] = f'Broker rejected connection: {reason}'
                    print(_serial_status['mqtt_error'],flush=True)
                    return
                _last_mqtt_status = _last_ha_discovery = _ha_map_discovery_at = 0
                _mqtt_wake.set()
            def disconnected(client,userdata,flags,reason,properties):
                _serial_status['mqtt_connected'] = False
                if reason != 0:
                    _serial_status['mqtt_error'] = f'Broker connection closed: {reason}'
            client.on_connect = connected
            client.on_disconnect = disconnected
            _mqtt_config = cfg
            client.reconnect_delay_set(min_delay=1,max_delay=60)
            client.connect_async(cfg['host'],int(cfg.get('port',8883)),30)
            client.loop_start()
            _mqtt=client
            print('MQTT background connection started',flush=True)
        if not _mqtt.is_connected():
            return
        publish_notification_events(_mqtt,topic)
        publish_ha_map(_mqtt,topic)
        _mqtt.publish(topic+'/availability','online',retain=True,qos=1)
        stats=overview_data()
        if time.monotonic()-_last_mqtt_status>=15:
            info=_mqtt.publish(
                topic+'/status',
                json.dumps({
                    'receiver':'receiver-1',
                    'connected':_serial_status['connected'],
                    'active_flights':stats['active_flights'],
                    'active_detections':stats['active_detections'],
                    'active_airborne':stats['active_airborne'],
                    'total_detections':stats['total_detections'],
                    'total_airborne':stats['total_airborne'],
                    **{key:value for key,value in dashboard_summary().items()
                       if key not in {'latest_aircraft','latest_aircraft_name','latest_serial_number',
                                      'latest_operator_id','latest_latitude','latest_longitude'}},
                    'position_sharing': SHARE_POSITIONS,
                    'updated_at':iso()
                }),
                retain=True,qos=1
            )
            if info.rc == mqtt.MQTT_ERR_SUCCESS:
                _last_mqtt_status=time.monotonic()
        live=db().execute('''SELECT f.id,f.uas_id,f.protocol,COALESCE(p.ts,f.last_seen) AS ts,p.lat,p.lon,
            COALESCE(f.latest_altitude,p.alt_geo) AS alt_geo,
            COALESCE(f.latest_height,p.height_agl) AS height_agl,
            COALESCE(f.latest_speed,p.speed) AS speed,
            p.vspeed,
            COALESCE(f.latest_heading,p.heading) AS heading,
            COALESCE(f.latest_rssi,p.rssi) AS rssi,
            f.operational_status,f.status_updated_at,
            f.position_available,
            COALESCE(n.published,1) AS notification_published
            FROM flights f LEFT JOIN points p ON p.id=(SELECT max(p2.id) FROM points p2 WHERE p2.flight_id=f.id) LEFT JOIN flight_notification_ledger n ON n.flight_id=f.id
            WHERE f.ended_at IS NULL AND f.last_seen>=?''',((datetime.now(timezone.utc)-timedelta(minutes=3)).isoformat().replace('+00:00','Z'),)).fetchall()
        for row in live if SHARE_POSITIONS else ():
            # Publish aircraft telemetry only; operator identity and operator coordinates are never emitted.
            payload=track_payload(row)
            payload.pop('uas_id',None)
            info=_mqtt.publish(
                topic+'/tracks/'+row['id'],
                json.dumps(payload),
                retain=False,
                qos=1 if payload['new_flight'] else 0
            )
            if info.rc != mqtt.MQTT_ERR_SUCCESS:
                print(f"MQTT publish failed: {info.rc}",flush=True)
                continue
            if payload['new_flight']:
                try:
                    info.wait_for_publish(timeout=5)
                    if not info.is_published():
                        raise RuntimeError('MQTT acknowledgement timed out')
                    db().execute(
                        'UPDATE flight_notification_ledger SET published=1 WHERE flight_id=? AND published=0',
                        (row['id'],)
                    )
                    commit()
                    print(f"MQTT detection acknowledged: {row['id']}",flush=True)
                except Exception as e:
                    print(f"MQTT detection pending: {row['id']}: {e}",flush=True)
        if time.time()-_last_ha_discovery>300:
            base=f'homeassistant/sensor/{INSTALLATION}'
            for key,name,unit in [('active_flights','Active flights',''),('receiver_connected','Receiver connected','')]:
                payload={'name':name,'state_topic':topic+'/status','value_template':'{{ value_json.active_flights }}' if key=='active_flights' else '{{ "ON" if value_json.connected else "OFF" }}','unique_id':INSTALLATION+'_'+key,'availability_topic':topic+'/availability','expire_after':60,'device':{'identifiers':[INSTALLATION],'name':'Drone Tracker'}}
                _mqtt.publish(f'{base}/{key}/config',json.dumps(payload),retain=True)
            for key,name in [
                ('active_detections','Active detections'),
                ('active_airborne','Airborne aircraft'),
                ('total_detections','Total detections'),
                ('total_airborne','Recorded airborne flights'),
                ('detections_today','Detections today'),
                ('flights_today','Flights today'),
                ('new_aircraft_today','New aircraft today'),
                ('returning_aircraft_today','Returning aircraft today'),
                ('known_aircraft_today','Known aircraft today'),
                ('own_aircraft_today','Own aircraft today'),
                ('latest_aircraft_classification','Latest aircraft classification'),
                ('latest_identity_match','Latest identity match'),
                ('total_unique_aircraft','Total unique aircraft'),
                ('total_known_aircraft','Total known aircraft'),
                ('total_own_aircraft','Total own aircraft'),
                ('total_returning_aircraft','Total returning aircraft'),
                ('latest_height','Latest height'),
                ('latest_heading','Latest heading'),
                ('latest_heading_direction','Latest heading direction'),
                ('latest_speed','Latest speed'),
                ('latest_protocol','Latest protocol'),
                ('latest_rssi','Latest RSSI'),
                ('latest_status','Latest operational status'),
                ('latest_gps','Latest GPS status'),
                ('latest_detection','Latest detection time')
            ]:
                payload={
                    'name':name,
                    'state_topic':topic+'/status',
                    'value_template':'{{ value_json.'+key+' }}',
                    'unique_id':INSTALLATION+'_'+key,
                    'expire_after':60,
                    'availability_topic':topic+'/availability',
                    'device':{
                        'identifiers':[INSTALLATION],
                        'name':'Drone Tracker'
                    }
                }
                units = {
                    'latest_height':'ft',
                    'latest_heading':'°',
                    'latest_speed':'m/s',
                    'latest_latitude':'°',
                    'latest_longitude':'°'
                }
                if key in units:
                    payload['unit_of_measurement']=units[key]
                if key=='latest_rssi':
                    payload['unit_of_measurement']='dBm'
                    payload['device_class']='signal_strength'
                if key=='latest_detection':
                    payload['device_class']='timestamp'
                _mqtt.publish(
                    f'{base}/{key}/config',
                    json.dumps(payload),
                    retain=True,qos=1
                )
            _last_ha_discovery=time.time()
        _serial_status.pop('mqtt_error',None)
    except Exception as e:
        _serial_status['mqtt_error']=str(e)[:240]
        print(f'MQTT error: {e}',flush=True)

def retention_worker():
    while True:
        try:
            with _lock, db() as c:
                days=int(setting('retention_days',365))
                cutoff=(datetime.now(timezone.utc)-timedelta(days=days)).isoformat().replace('+00:00','Z')
                expire_detections(c)
                c.execute("DELETE FROM flights WHERE last_seen < ?",(cutoff,))
                c.execute("DELETE FROM events WHERE ts < ?",(cutoff,))
        except Exception:pass
        time.sleep(86400)

@database_locked
def dashboard_summary():
    c=db()
    today=datetime.now(DISPLAY_TIMEZONE).replace(
        hour=0,minute=0,second=0,microsecond=0
    ).astimezone(timezone.utc).isoformat(
        timespec='milliseconds'
    ).replace('+00:00','Z')

    latest=c.execute("""
        SELECT f.*, p.lat, p.lon,
            a.id_type AS reported_id_type
        FROM flights f
        LEFT JOIN points p ON p.id=(
            SELECT max(id) FROM points WHERE flight_id=f.id
        )
        LEFT JOIN aircraft_detections d ON d.id=f.id
        LEFT JOIN aircraft a ON a.id=d.aircraft_id
        ORDER BY f.last_seen DESC LIMIT 1
    """).fetchone()

    result={
        'detections_today':c.execute(
            'SELECT COUNT(*) FROM flights WHERE first_seen>=?',
            (today,)
        ).fetchone()[0],
        'flights_today':c.execute(
            'SELECT COUNT(*) FROM airborne_flights WHERE started_at>=?',
            (today,)
        ).fetchone()[0],
        'latest_aircraft':'Unknown',
        'latest_serial_number':'Not received',
        'latest_operator_id':'Not received',
        'latest_height':None,
        'latest_heading':None,
        'latest_heading_direction':'Unknown',
        'latest_speed':None,
        'latest_latitude':None,
        'latest_longitude':None,
        'latest_protocol':'Unknown',
        'latest_rssi':None,
        'latest_status':'Unknown',
        'latest_gps':'Unavailable',
        'latest_detection':None
    }

    daily = c.execute('SELECT classification,count(DISTINCT aircraft_id) AS n FROM ('
                      + register.DETECTION_DETAILS + " WHERE d.first_seen>=? AND a.serial IS NOT NULL AND d.identity_match='reported') GROUP BY classification",
                      (today,)).fetchall()
    counts = {row['classification']:row['n'] for row in daily}
    for classification in register.CLASSES:
        result[classification+'_aircraft_today'] = counts.get(classification,0)

    result.update({
        'latest_aircraft_name': 'Unknown',
        'latest_aircraft_classification': 'Unknown',
        'latest_identity_match': 'Unknown',
        'total_unique_aircraft': c.execute(
            'SELECT count(*) FROM aircraft WHERE serial IS NOT NULL'
        ).fetchone()[0],
        'total_known_aircraft': c.execute(
            "SELECT count(*) FROM aircraft WHERE profile_class='known'"
        ).fetchone()[0],
        'total_own_aircraft': c.execute(
            "SELECT count(*) FROM aircraft WHERE profile_class='own'"
        ).fetchone()[0],
        'total_returning_aircraft': c.execute(
            '''SELECT count(*) FROM aircraft a
               WHERE a.serial IS NOT NULL
               AND a.profile_class IS NULL
               AND (SELECT count(*) FROM aircraft_detections d
                    WHERE d.aircraft_id=a.id
                    AND d.identity_match='reported') > 1'''
        ).fetchone()[0]
    })

    latest_profile = c.execute(
        'SELECT id FROM flights ORDER BY last_seen DESC LIMIT 1'
    ).fetchone()

    if latest_profile:
        profile = register.details(c, latest_profile['id'])
        result.update(
            latest_aircraft_name=(
                profile.get('aircraft_name')
                or profile.get('reported_serial')
                or 'Unknown'
            ),
            latest_aircraft_classification=(
                profile.get('classification') or 'Unknown'
            ),
            latest_identity_match=(
                profile.get('identity_match') or 'Unknown'
            )
        )

    if latest:
        r=dict(latest)
        heading = r['latest_heading']
        directions = ['N','NE','E','SE','S','SW','W','NW']
        heading_valid = heading is not None and 0 <= heading < 360
        gps = r['position_available']==1 and valid_coord(
            r['lat'],r['lon']
        )
        result.update(
            latest_serial_number=(
                r['uas_id'] if r['reported_id_type']==1
                and r['uas_id'] else 'Not received'
            ),
            latest_operator_id=r['operator_id'] or 'Not received',
            latest_height=round(r['latest_height']*3.28084,1)
                if r['latest_height'] is not None else None,
            latest_height_reference=r['latest_height_reference'],
            latest_heading=round(heading,1) if heading_valid else None,
            latest_heading_direction=directions[
                int((heading+22.5)//45)%8
            ] if heading_valid else 'Unknown',
            latest_speed=round(r['latest_speed'],1)
                if r['latest_speed'] is not None else None,
            latest_latitude=round(r['lat'],7) if gps else None,
            latest_longitude=round(r['lon'],7) if gps else None,
        )
        result.update(
            latest_aircraft=r['uas_id'] or 'Unknown',
            latest_protocol=r['protocol'] or 'Unknown',
            latest_rssi=r['latest_rssi'],
            latest_status='Inactive' if r['ended_at'] else {
                0:'Unknown',1:'Grounded',2:'Airborne',
                3:'Emergency',4:'Remote ID failure'
            }.get(r['operational_status'],'Unknown'),
            latest_gps='Available' if r['position_available']==1
                else 'Unavailable',
            latest_detection=r['last_seen']
        )
    return result

@database_locked
def overview_data():
    c=db(); active=c.execute("SELECT COUNT(*) n FROM flights WHERE ended_at IS NULL AND last_seen>=?",((datetime.now(timezone.utc)-timedelta(minutes=3)).isoformat().replace('+00:00','Z'),)).fetchone()['n']
    total=c.execute('SELECT COUNT(*) n FROM aircraft_detections').fetchone()['n']; pts=c.execute('SELECT COUNT(*) n FROM points').fetchone()['n']
    airborne=c.execute('''SELECT COUNT(*) FROM airborne_flights WHERE ended_at IS NULL''').fetchone()[0]
    total_airborne=c.execute(
        'SELECT COUNT(*) FROM aircraft_airborne'
    ).fetchone()[0]
    return {
        'active_flights':active,
        'active_detections':active,
        'active_airborne':airborne,
        'total_flights':total,
        'total_detections':total,
        'total_airborne':total_airborne,
        'total_points':pts,
        'receiver':_serial_status.copy()
    }


class AircraftProfile(BaseModel):
    name: str = Field('',max_length=100)
    notes: str = Field('',max_length=2000)
    profile_class: Literal['known','own'] | None = None
    notify_detected: bool | None = None
    notify_airborne: bool | None = None


class NotificationPreference(BaseModel):
    detected: bool
    airborne: bool


@app.get('/api/aircraft',dependencies=[Depends(require_auth)])
@database_locked
def aircraft_list(q: str='', limit: int=100, offset: int=0):
    pattern = '%'+q.strip()[:100]+'%'
    return [dict(row) for row in db().execute(register.PROFILE_LIST + """
        WHERE coalesce(a.serial,'') LIKE ? OR a.name LIKE ?
        ORDER BY last_seen DESC,a.id LIMIT ? OFFSET ?
    """,(pattern,pattern,max(1,min(limit,200)),max(0,offset)))]


@app.get('/api/aircraft/{aircraft_id}',dependencies=[Depends(require_auth)])
@database_locked
def aircraft_profile(aircraft_id: str, offset: int=0):
    c = db()
    row = c.execute(register.PROFILE_LIST+' WHERE a.id=?',(aircraft_id,)).fetchone()
    if not row:
        raise HTTPException(404,'Aircraft not found')
    return {
        **dict(row),
        'notes':c.execute('SELECT notes FROM aircraft WHERE id=?',(aircraft_id,)).fetchone()[0],
        'alias_history':[dict(r) for r in c.execute("""
            SELECT m.alias,m.first_seen,m.last_seen,EXISTS(
                SELECT 1 FROM aircraft_aliases other
                WHERE other.alias=m.alias AND other.aircraft_id<>m.aircraft_id
            ) AS conflict FROM aircraft_aliases m WHERE m.aircraft_id=?
            ORDER BY m.last_seen DESC,m.alias LIMIT 50 OFFSET ?
        """,(aircraft_id,max(0,offset)))],
        'detections_history':[dict(r) for r in c.execute("""
            SELECT d.id,d.first_seen,d.last_seen,d.identity_match,
                f.operator_id,f.operator_id_updated_at,
                f.id IS NOT NULL AS track_available
            FROM aircraft_detections d LEFT JOIN flights f ON f.id=d.id WHERE d.aircraft_id=?
            ORDER BY d.first_seen DESC,d.id LIMIT 50 OFFSET ?
        """,(aircraft_id,max(0,offset)))],
        'airborne_history':[dict(r) for r in c.execute("""
            SELECT f.* FROM aircraft_airborne f JOIN aircraft_detections d ON d.id=f.detection_id
            WHERE d.aircraft_id=? ORDER BY f.started_at DESC,f.id LIMIT 50 OFFSET ?
        """,(aircraft_id,max(0,offset)))]
    }


@app.put('/api/aircraft/{aircraft_id}',dependencies=[Depends(require_auth)])
@database_locked
def save_aircraft_profile(aircraft_id: str, profile: AircraftProfile):
    with db() as c:
        updated = c.execute("""
            UPDATE aircraft SET name=?,notes=?,profile_class=?,notify_detected=?,notify_airborne=?
            WHERE id=?
        """,(profile.name.strip(),profile.notes.strip(),profile.profile_class,
              profile.notify_detected,profile.notify_airborne,aircraft_id))
        if not updated.rowcount:
            raise HTTPException(404,'Aircraft not found')
    _mqtt_wake.set()
    return aircraft_profile(aircraft_id)


@app.get('/api/aircraft-notification-preferences',dependencies=[Depends(require_auth)])
@database_locked
def aircraft_notification_preferences():
    return {r['classification']:{'detected':bool(r['detected']),'airborne':bool(r['airborne'])}
            for r in db().execute('SELECT * FROM aircraft_notification_defaults')}


@app.put('/api/aircraft-notification-preferences',dependencies=[Depends(require_auth)])
@database_locked
def save_aircraft_notification_preferences(preferences: dict[str,NotificationPreference]):
    if set(preferences) != set(register.CLASSES):
        raise HTTPException(400,'Supply preferences for new, returning, known and own aircraft')
    with db() as c:
        c.executemany('UPDATE aircraft_notification_defaults SET detected=?,airborne=? WHERE classification=?',
                      [(pref.detected,pref.airborne,key) for key,pref in preferences.items()])
    return aircraft_notification_preferences()


@app.get('/health')
def health():return {'ok':True,'service':'drone-tracker','version':'1.0.0'}
@app.get('/api/auth')
def auth_status(req:Request):
    return {'authenticated':sessions.valid(req.cookies.get('drone_session')),'configured':True}
@app.post('/api/login')
def login(data:Login,response:Response,request:Request):
    token, status = sessions.issue(data.password, request.client.host if request.client else 'unknown')
    if token is None:
        raise HTTPException(status,'Too many attempts' if status==429 else 'Incorrect password',
                            headers={'Retry-After':'60'} if status==429 else None)
    sessions.revoke(request.cookies.get('drone_session'))
    response.set_cookie('drone_session',token,httponly=True,samesite='strict',
                        secure=os.getenv('DRONE_COOKIE_SECURE')=='1' or request.url.scheme=='https',
                        max_age=sessions.lifetime)
    return {'ok':True}
@app.post('/api/logout')
def logout(response:Response,request:Request):
    sessions.revoke(request.cookies.get('drone_session'))
    response.delete_cookie('drone_session',httponly=True,samesite='strict',
                           secure=os.getenv('DRONE_COOKIE_SECURE')=='1' or request.url.scheme=='https')
    return {'ok':True}
@app.get('/api/state',dependencies=[Depends(require_auth)])
def state():return {**overview_data(),**dashboard_summary(),'settings':settings_get(),'receivers':receivers_get()}
@app.post('/api/ingest',dependencies=[Depends(require_auth)])
def api_ingest(payload:dict):
    # Protected synthetic/test ingress. It accepts protocol-shaped JSON and cannot transmit RF.
    if os.getenv('DRONE_ENABLE_HTTP_INGEST') != '1':
        raise HTTPException(404,'HTTP ingestion is disabled')
    return {'accepted':len(ingest(payload))}
@app.post('/api/ingest/{receiver_id}',dependencies=[Depends(require_auth)])
def api_ingest_receiver(receiver_id:str,payload:dict):
    if os.getenv('DRONE_ENABLE_HTTP_INGEST') != '1':
        raise HTTPException(404,'HTTP ingestion is disabled')
    if not db().execute('SELECT 1 FROM receivers WHERE id=? AND enabled=1',(receiver_id,)).fetchone():raise HTTPException(404,'Receiver is not registered or enabled')
    return {'accepted':len(ingest(payload,receiver_id))}
@app.get('/api/flights',dependencies=[Depends(require_auth)])
@database_locked
def flights(q:str='',limit:int=500,offset:int=0):
    limit=max(1,min(limit,1000)); like='%'+q.replace('%','')+'%'
    rows=db().execute('''SELECT f.*, (SELECT COUNT(*) FROM points p WHERE p.flight_id=f.id) points,
      (SELECT lat FROM points p WHERE p.flight_id=f.id ORDER BY ts DESC LIMIT 1) lat,
      (SELECT lon FROM points p WHERE p.flight_id=f.id ORDER BY ts DESC LIMIT 1) lon,
      (SELECT alt_geo FROM points p WHERE p.flight_id=f.id ORDER BY ts DESC LIMIT 1) altitude,
      (SELECT speed FROM points p WHERE p.flight_id=f.id ORDER BY ts DESC LIMIT 1) speed,
      COALESCE(f.latest_rssi,
      (SELECT rssi FROM points p WHERE p.flight_id=f.id ORDER BY ts DESC LIMIT 1)) rssi
      FROM flights f LEFT JOIN aircraft_detections d ON d.id=f.id LEFT JOIN aircraft a ON a.id=d.aircraft_id
      WHERE COALESCE(f.uas_id,'') LIKE ? OR f.protocol LIKE ? OR COALESCE(a.name,'') LIKE ?
      ORDER BY f.last_seen DESC LIMIT ? OFFSET ?''',(like,like,like,limit,offset)).fetchall()
    cutoff=datetime.now(timezone.utc)-timedelta(minutes=3)
    result=[]
    for row in rows:
        item=dict(row)
        profile=register.details(db(),item['id'])
        profile.pop('notify_detected',None)
        profile.pop('notify_airborne',None)
        item.update(profile)
        item['active']=not item['ended_at'] and datetime.fromisoformat(item['last_seen'].replace('Z','+00:00'))>=cutoff
        item['operational_state'] = {
            0:'unknown',1:'grounded',2:'airborne',
            3:'emergency',4:'remote_id_failure'
        }.get(item.get('operational_status'),'unknown')
        if item.get('position_available') == 0:
            item['lat'] = None
            item['lon'] = None
        result.append(item)
    return result
@app.get('/api/flights/{fid}',dependencies=[Depends(require_auth)])
@database_locked
def flight(fid:str,offset:int=0):
    f=db().execute('SELECT * FROM flights WHERE id=?',(fid,)).fetchone()
    if not f:raise HTTPException(404,'Flight not found')
    offset=max(offset,0)
    pts=db().execute('SELECT ts,lat,lon,alt_geo,height_agl,height_reference,speed,vspeed,heading,rssi FROM points WHERE flight_id=? ORDER BY ts LIMIT 10001 OFFSET ?',(fid,offset)).fetchall()
    return {'flight':dict(f),'points':[dict(p) for p in pts[:10000]],
            'next_offset':offset+10000 if len(pts)>10000 else None}
@app.get('/api/overview',dependencies=[Depends(require_auth)])
def overview():return overview_data()
@app.get('/api/statistics',dependencies=[Depends(require_auth)])
@database_locked
def statistics():
    c=db(); days=c.execute("SELECT substr(first_seen,1,10) day,count(*) flights FROM flights GROUP BY day ORDER BY day DESC LIMIT 90").fetchall()
    heat=c.execute('SELECT round(lat,2) lat,round(lon,2) lon,count(*) weight FROM points WHERE lat IS NOT NULL GROUP BY round(lat,2),round(lon,2)').fetchall()
    return {'daily':[dict(r) for r in reversed(days)],'heatmap':[dict(r) for r in heat],'totals':overview_data()}
@app.get('/api/settings',dependencies=[Depends(require_auth)])
@database_locked
def settings_get():
    r=db().execute("SELECT lat,lon,name FROM receivers WHERE id='receiver-1'").fetchone() or {}
    return {'receiver_name':r['name'] if isinstance(r,sqlite3.Row) else 'Receiver','receiver_lat':r['lat'] if isinstance(r,sqlite3.Row) else None,'receiver_lon':r['lon'] if isinstance(r,sqlite3.Row) else None,'rings_km':setting('rings_km',[1,2,5]),'retention_days':setting('retention_days',365),'mqtt_namespace':mqtt_topic(setting('mqtt',{})),'mqtt':{k:v for k,v in setting('mqtt',{}).items() if k!='password'},'receivers':receivers_get()}
@app.put('/api/settings',dependencies=[Depends(require_auth)])
@database_locked
def settings_put(s:SettingsIn):
    if (s.receiver_lat is None)!=(s.receiver_lon is None) or (s.receiver_lat is not None and not valid_coord(s.receiver_lat,s.receiver_lon)):raise HTTPException(400,'Receiver latitude and longitude must both be valid')
    if any(x<=0 or x>1000 for x in s.rings_km):raise HTTPException(400,'Ring distances must be between 0 and 1000 km')
    if (not valid_topic_prefix(s.mqtt_topic) or not 1<=s.mqtt_port<=65535 or
            len(s.mqtt_host)>253 or len(s.mqtt_user)>256 or
            (s.mqtt_host.strip() and not re.fullmatch(r'[A-Za-z0-9_.:-]+',s.mqtt_host.strip()))):
        raise HTTPException(400,'Invalid MQTT broker settings')
    if not 1<=s.retention_days<=36500:raise HTTPException(400,'Retention must be 1–36500 days')
    db().execute("UPDATE receivers SET name=?,lat=?,lon=? WHERE id='receiver-1'",(s.receiver_name[:80],s.receiver_lat,s.receiver_lon)); set_setting('rings_km',s.rings_km);set_setting('retention_days',s.retention_days)
    set_setting('mqtt',{'host':s.mqtt_host.strip(),'port':s.mqtt_port,'user':s.mqtt_user,'topic':s.mqtt_topic}); commit(); return settings_get()
@database_locked
def receivers_get():return [dict(r) for r in db().execute('SELECT id,name,lat,lon,enabled,created_at FROM receivers ORDER BY created_at')]
@app.get('/api/receivers',dependencies=[Depends(require_auth)])
def receivers():return receivers_get()
@app.post('/api/receivers',dependencies=[Depends(require_auth)])
@database_locked
def add_receiver(r:ReceiverIn):
    if r.lat is not None and not valid_coord(r.lat,r.lon):raise HTTPException(400,'Invalid receiver coordinates')
    try:db().execute('INSERT INTO receivers VALUES(?,?,?,?,?,?)',(r.id[:80],r.name[:80],r.lat,r.lon,int(r.enabled),iso()));commit()
    except sqlite3.IntegrityError:raise HTTPException(409,'Receiver already exists')
    return {'ok':True}
@database_locked
def export_rows(fid):
    if fid=='all': rows=db().execute('SELECT f.id flight_id,f.uas_id,f.protocol,f.first_seen,f.last_seen,p.* FROM flights f JOIN points p ON p.flight_id=f.id ORDER BY p.ts LIMIT 50001')
    else: rows=db().execute('SELECT f.id flight_id,f.uas_id,f.protocol,f.first_seen,f.last_seen,p.* FROM flights f JOIN points p ON p.flight_id=f.id WHERE f.id=? ORDER BY p.ts LIMIT 50001',(fid,))
    data=[dict(r) for r in rows]
    if len(data)>50000:
        raise HTTPException(413,'Export exceeds 50,000 points. Export a shorter track.')
    return data
@app.get('/api/export/{fmt}/{fid}',dependencies=[Depends(require_auth)])
def export(fmt:str,fid:str):
    rows=export_rows(fid)
    if fmt=='csv':
        o=io.StringIO(); keys=['flight_id','uas_id','protocol','ts','lat','lon','alt_geo','height_agl','speed','vspeed','heading','rssi']; w=csv.DictWriter(o,fieldnames=keys,extrasaction='ignore');w.writeheader()
        for row in rows:
            for key in ('uas_id','protocol'):
                value = row.get(key)
                if isinstance(value,str) and (value.startswith(('\t','\r','\n')) or
                        value.lstrip().startswith(('=','+','-','@','＝','＋','－','＠'))):
                    row[key] = "'"+value
            w.writerow(row)
        return StreamingResponse(iter([o.getvalue()]),media_type='text/csv',headers={'Content-Disposition':'attachment; filename="drone-tracks.csv"'})
    feats=[{'type':'Feature','properties':{k:r.get(k) for k in ('flight_id','uas_id','protocol','ts','alt_geo','height_agl','speed','vspeed','heading','rssi')},'geometry':{'type':'Point','coordinates':[r['lon'],r['lat']]}} for r in rows if r.get('lat') is not None and r.get('lon') is not None]
    if fmt=='geojson':return JSONResponse({'type':'FeatureCollection','features':feats},headers={'Content-Disposition':'attachment; filename="drone-tracks.geojson"'})
    if fmt=='kml':
        placemarks=''.join('<Placemark><name>'+xml_escape(str(f['properties'].get('uas_id') or f['properties']['flight_id']))+'</name><description>'+xml_escape(str(f['properties'].get('ts','')))+'</description><Point><coordinates>'+str(f['geometry']['coordinates'][0])+','+str(f['geometry']['coordinates'][1])+','+str(f['properties'].get('alt_geo') or 0)+'</coordinates></Point></Placemark>' for f in feats)
        return Response('<?xml version="1.0"?><kml xmlns="http://www.opengis.net/kml/2.2"><Document>'+placemarks+'</Document></kml>',media_type='application/vnd.google-earth.kml+xml',headers={'Content-Disposition':'attachment; filename="drone-tracks.kml"'})
    raise HTTPException(400,'Format must be csv, kml or geojson')
@app.post('/api/backup',dependencies=[Depends(require_auth)])
@database_locked
def backup():
    target=DATA/'backups'
    target.mkdir(mode=0o700,exist_ok=True)
    name=f"drone-tracker-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}-{secrets.token_hex(4)}.sqlite3"
    path=target/name
    os.close(os.open(path,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600))
    dest=sqlite3.connect(path)
    try:
        db().backup(dest)
    finally:
        dest.close()
    return {'file':name}
@app.get('/api/backups',dependencies=[Depends(require_auth)])
def backups():
    p=DATA/'backups';p.mkdir(mode=0o700,exist_ok=True);return [{'name':x.name,'size':x.stat().st_size,'modified':datetime.fromtimestamp(x.stat().st_mtime,timezone.utc).isoformat()} for x in sorted(p.glob('drone-tracker-*.sqlite3'),key=lambda z:z.stat().st_mtime,reverse=True) if not x.is_symlink()]
@app.post('/api/restore/{name}',dependencies=[Depends(require_auth)])
@database_locked
def restore(name:str):
    if not re.fullmatch(r'drone-tracker-[0-9]{8}T[0-9]{6}Z(?:-[0-9a-f]{8})?\.sqlite3',name):
        raise HTTPException(400,'Invalid backup name')
    src=DATA/'backups'/name
    if src.is_symlink() or not src.is_file():raise HTTPException(404,'Backup not found')
    global _conn
    source=sqlite3.connect(src.resolve().as_uri()+'?mode=ro',uri=True)
    try:
        source.execute('PRAGMA trusted_schema=OFF')
        required = {'receivers','flights','points','settings','airborne_flights',
                    'notification_outbox','aircraft','aircraft_detections','aircraft_airborne'}
        tables = {r[0] for r in source.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
        if (not required.issubset(tables) or source.execute('PRAGMA integrity_check').fetchone()[0]!='ok'
                or source.execute('PRAGMA foreign_key_check').fetchone()):
            raise HTTPException(400,'Unsupported or inconsistent tracker backup')
        rollback_file = backup()['file']
        source.backup(db())
    except sqlite3.DatabaseError:
        raise HTTPException(400,'Invalid tracker backup')
    finally:
        source.close()
    _conn.close()
    _conn=None
    db()
    return {'restored':name,'rollback_backup':rollback_file}


def render_dashboard(name):
    nonce=secrets.token_urlsafe(24)
    external=os.getenv('DRONE_EXTERNAL_TILES') == '1'
    html=(ROOT/'static'/name).read_text(encoding='utf-8')
    html=html.replace('OPENRID_SCRIPT_NONCE',nonce).replace('OPENRID_TILE_SETTING','yes' if external else 'no')
    images="'self' data:"
    if external:
        images += " https://*.tile.openstreetmap.org https://server.arcgisonline.com https://services.arcgisonline.com"
    policy=(f"default-src 'none'; script-src 'self' 'nonce-{nonce}'; style-src 'self' 'unsafe-inline'; "
            f"img-src {images}; connect-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'")
    return HTMLResponse(html,headers={'Content-Security-Policy':policy,'Cache-Control':'no-store',
                                     'Referrer-Policy':'no-referrer','X-Content-Type-Options':'nosniff'})


@app.get('/',response_class=HTMLResponse)
def index():return render_dashboard('index.html')
@app.get('/map',response_class=HTMLResponse)
def map_only():
    return render_dashboard('map.html')

app.mount('/static/vendor',StaticFiles(directory=ROOT/'static/vendor',check_dir=False),name='vendor')
