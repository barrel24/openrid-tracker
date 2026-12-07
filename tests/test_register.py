import sqlite3
import unittest

import aircraft_register as register


class RegisterTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.db.execute('PRAGMA foreign_keys=ON')
        self.db.executescript("""
            CREATE TABLE flights(id TEXT PRIMARY KEY, track_key TEXT, uas_id TEXT,
                first_seen TEXT, last_seen TEXT);
            CREATE TABLE airborne_flights(id TEXT PRIMARY KEY, detection_id TEXT
                REFERENCES flights(id) ON DELETE CASCADE, started_at TEXT, ended_at TEXT,
                end_reason TEXT);
            INSERT INTO flights VALUES('historical','receiver:11111111111111111111111111111111',
                'SYNTHETIC-ID','2025-01-01T10:00:00Z','2025-01-01T10:05:00Z');
            INSERT INTO airborne_flights VALUES('airborne','historical','2025-01-01T10:01:00Z',
                '2025-01-01T10:04:00Z','landed');
        """)

    def test_backfill_is_idempotent_and_survives_retention(self):
        register.migrate(self.db)
        register.migrate(self.db)
        first = register.details(self.db, 'historical')
        self.assertEqual(first['reported_serial'], 'SYNTHETIC-ID')
        self.assertIsNone(first['reported_id_type'])
        self.db.execute('DELETE FROM flights')
        self.assertEqual(self.db.execute('SELECT count(*) FROM airborne_flights').fetchone()[0], 0)
        self.assertEqual(self.db.execute('SELECT count(*) FROM aircraft_airborne').fetchone()[0], 1)
        self.assertEqual(self.db.execute('PRAGMA foreign_key_check').fetchall(), [])

    def test_typed_upgrade_and_conflicting_alias(self):
        register.migrate(self.db)
        alias = 'receiver:' + '1'*32
        now = '2025-01-02T10:00:00Z'
        original = register.details(self.db, 'historical')['aircraft_id']
        register.observe(self.db, 'same-aircraft', now, now, alias, 'SYNTHETIC-ID', 1)
        self.assertEqual(register.details(self.db, 'same-aircraft')['aircraft_id'], original)
        register.observe(self.db, 'other-aircraft', now, now, alias, 'SYNTHETIC-ID', 2)
        other = register.details(self.db, 'other-aircraft')
        self.assertNotEqual(other['aircraft_id'], original)
        self.assertEqual(other['identity_match'], 'conflict')
        register.observe(self.db, 'ambiguous', now, now, alias, None, None)
        self.assertIsNone(register.details(self.db, 'ambiguous')['aircraft_id'])
