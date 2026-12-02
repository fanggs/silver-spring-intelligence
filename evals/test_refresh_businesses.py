"""Exercise inventory additions, removals and failed publication offline."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from get_data.database import initialize_database
from get_data.refresh_businesses import refresh


class InventoryRefreshTests(unittest.TestCase):
    def setUp(self):
        self.folder = TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.db = Path(self.folder.name) / 'test.db'
        initialize_database(self.db)
        shape = json.dumps({'type': 'Polygon', 'coordinates': [[[0, 0], [2, 0], [2, 2], [0, 2], [0, 0]]]})
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("INSERT INTO tract_data (geoid,tract_name,state_fips,county_fips,tract_code,geometry_geojson) VALUES ('t','Test','24','031','1',?)", (shape,))
            db.execute("INSERT INTO data_sources VALUES ('osm_businesses','Businesses','OSM','url','county','old','old','note')")
        # Small fixtures do not contain the unrelated Census tables required
        # by the full validator. Publication failure is tested separately.
        self.validator = patch('get_data.refresh_businesses.validate_database')
        self.validate = self.validator.start()
        self.addCleanup(self.validator.stop)
        refresh(self.db, payload=self.payload(range(1, 6)))

    def payload(self, ids):
        return {'elements': [{'type': 'node', 'id': i, 'lat': 1, 'lon': 1,
                              'tags': {'name': f'Shop {i}', 'shop': 'books'}} for i in ids]}

    def snapshot(self):
        with closing(sqlite3.connect(self.db)) as db:
            return (db.execute('SELECT * FROM businesses ORDER BY business_id').fetchall(),
                    db.execute('SELECT * FROM data_sources').fetchall())

    def test_new_changed_removed_and_outside_county(self):
        payload = self.payload(range(2, 8))
        payload['elements'][0]['tags']['name'] = 'Renamed shop'
        payload['elements'][-1]['lon'] = 9
        result = refresh(self.db, payload=payload)
        self.assertEqual(result, {'before': 5, 'after': 5, 'added': 1, 'removed': 1})
        rows, sources = self.snapshot()
        self.assertIn('Renamed shop', [r[1] for r in rows])
        self.assertNotEqual(sources[0][6], 'old')

    def test_bad_downloads_and_hidden_losses_preserve_snapshot(self):
        before = self.snapshot()
        for payload in ({'elements': []}, {'remark': 'timeout', **self.payload(range(1, 6))},
                        self.payload([1, 2, 10, 11, 12, 13])):
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                refresh(self.db, payload=payload)
            self.assertEqual(self.snapshot(), before)

    def test_validation_failure_preserves_data_and_metadata(self):
        before = self.snapshot()
        self.validate.side_effect = ValueError('invalid candidate')
        with self.assertRaises(ValueError):
            refresh(self.db, payload=self.payload(range(1, 7)))
        self.assertEqual(self.snapshot(), before)

    def test_download_failure_preserves_snapshot(self):
        before = self.snapshot()
        with patch('get_data.refresh_businesses.fetch_businesses', side_effect=RuntimeError('offline')):
            with self.assertRaises(RuntimeError):
                refresh(self.db)
        self.assertEqual(self.snapshot(), before)


if __name__ == '__main__':
    unittest.main()
