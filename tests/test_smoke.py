import os, tempfile, unittest
from pathlib import Path
from unittest.mock import patch
_tmp=tempfile.TemporaryDirectory()
os.environ.update(DRONE_DB=str(Path(_tmp.name)/'test.sqlite3'),DRONE_SESSION_SECRET='synthetic-test-only-not-a-real-secret',DRONE_ADMIN_PASSWORD='synthetic-test-only')
import main
class Smoke(unittest.TestCase):
    @classmethod
    def tearDownClass(cls):
        if main._conn is not None:
            main._conn.close()
            main._conn=None
        _tmp.cleanup()

    def test_ingest(self):
        main.ingest({'type':'basic_id','proto':'wifi','mac':'02:00:00:00:00:01','uas_id':'TEST-AIRCRAFT','id_type':1})
        main.ingest({'type':'operator_id','mac':'02:00:00:00:00:01','op_id':'TEST-OPERATOR'})
        main.ingest({'type':'location','mac':'02:00:00:00:00:01','status':2,'lat':10.0,'lon':20.0,'height_agl':12,'speed':3,'heading':90})
        s=main.dashboard_summary()
        self.assertEqual(s['latest_serial_number'],'TEST-AIRCRAFT')
        self.assertEqual(s['latest_operator_id'],'Not received')
        self.assertEqual(s['latest_speed'],3)
        self.assertEqual(main.db().execute('PRAGMA integrity_check').fetchone()[0],'ok')
        self.assertEqual(main.db().execute('SELECT count(*) FROM airborne_flights').fetchone()[0],1)
        with patch.object(main,'COLLECT_OPERATOR_IDS',True):
            main.ingest({'type':'operator_id','mac':'02:00:00:00:00:01','op_id':'TEST-OPERATOR'})
        self.assertEqual(main.dashboard_summary()['latest_operator_id'],'TEST-OPERATOR')
    def test_invalid_position(self):
        self.assertFalse(main.valid_coord(0,0))
