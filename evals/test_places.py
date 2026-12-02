"""Addresses and map locations for listed places, and model-call limits.

Run: python -m unittest discover -s evals -p 'test_*.py' -v
No network: OpenStreetMap and the model are replaced with stubs.
"""
from contextlib import closing
from pathlib import Path
import shutil
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from answers import main
from get_data import fetch_addresses

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "silverspring.db"


class AddressBuildTests(unittest.TestCase):
    def test_address_uses_only_tagged_parts(self):
        self.assertEqual(fetch_addresses.format_address({
            "addr:housenumber": "8401", "addr:street": "Colesville Road", "addr:unit": "140",
            "addr:city": "Silver Spring", "addr:state": "MD", "addr:postcode": "20910"}),
            "8401 Colesville Road, Unit 140, Silver Spring, MD 20910")
        self.assertEqual(fetch_addresses.format_address({"addr:housenumber": "8317", "addr:street": "Fenton Street"}),
                         "8317 Fenton Street")
        # A street with no number, or a number with no street, is not an address.
        self.assertIsNone(fetch_addresses.format_address({"addr:street": "Fenton Street"}))
        self.assertIsNone(fetch_addresses.format_address({"addr:housenumber": "12"}))

    def test_point_in_building_outline(self):
        square = [(0, 0), (1, 0), (1, 1), (0, 1), (0, 0)]
        self.assertTrue(fetch_addresses.point_in_ring(0.5, 0.5, square))
        self.assertFalse(fetch_addresses.point_in_ring(1.5, 0.5, square))

    def test_build_keeps_every_place_and_records_where_each_address_came_from(self):
        with tempfile.TemporaryDirectory() as folder:
            copy = Path(folder) / "copy.db"
            shutil.copy(DB, copy)
            with closing(sqlite3.connect(copy)) as con:
                places = fetch_addresses.collect_places(con)
            refs = sorted(places)
            own, inside = refs[0], refs[1]

            def tags(wanted):
                return {own: {"addr:housenumber": "1", "addr:street": "Test Street"}}

            def buildings(points):
                return ({inside: "2 Building Road"} if inside in points else {}), 0

            with patch.object(fetch_addresses, "validate_database"):
                counts = fetch_addresses.build_locations(copy, fetch_tags=tags, fetch_buildings=buildings, buildings="all")
            with closing(sqlite3.connect(copy)) as con:
                stored = dict(((r[0], (r[1], r[2])) for r in con.execute("SELECT osm_ref, address, address_basis FROM place_locations")))
                businesses = con.execute("SELECT COUNT(*) FROM businesses").fetchone()[0]
            self.assertEqual(len(stored), len(places))
            self.assertEqual(stored[own], ("1 Test Street", "listing"))
            self.assertEqual(stored[inside][1], "building" if stored[inside][0] == "2 Building Road" else "listing")
            self.assertEqual(counts["places"], len(places))
            # Nothing else in the database changes.
            with closing(sqlite3.connect(DB)) as original:
                self.assertEqual(businesses, original.execute("SELECT COUNT(*) FROM businesses").fetchone()[0])


class RefreshTests(unittest.TestCase):
    def test_building_address_from_an_earlier_run_survives_an_overpass_outage(self):
        with tempfile.TemporaryDirectory() as folder:
            copy = Path(folder) / "copy.db"
            shutil.copy(DB, copy)
            with closing(sqlite3.connect(copy)) as con:
                places = fetch_addresses.collect_places(con)
            ref = next(r for r, p in places.items() if not p["address"])
            no_tags = lambda wanted: {}
            with patch.object(fetch_addresses, "validate_database"):
                fetch_addresses.build_locations(copy, fetch_tags=no_tags, buildings="all",
                                                fetch_buildings=lambda pts: ({ref: "5 Kept Road"}, 0))
                fetch_addresses.build_locations(copy, fetch_tags=no_tags, buildings="all",
                                                fetch_buildings=lambda pts: ({}, len(pts)))  # Overpass down
            with closing(sqlite3.connect(copy)) as con:
                self.assertEqual(con.execute("SELECT address, address_basis FROM place_locations WHERE osm_ref=?", (ref,)).fetchone(),
                                 ("5 Kept Road", "building"))

    def test_hours_website_and_phone_come_from_tags(self):
        details = fetch_addresses.place_details({"opening_hours": "Mo-Fr 11:00-21:00", "website": "example.com", "phone": "+1 301 555 0100"})
        self.assertEqual(details, {"opening_hours": "Mo-Fr 11:00-21:00", "website": "https://example.com", "phone": "+1 301 555 0100"})

    def test_county_refresh_replaces_only_when_every_check_passes(self):
        from get_data import refresh_county
        with tempfile.TemporaryDirectory() as folder:
            copy = Path(folder) / "copy.db"
            shutil.copy(DB, copy)
            with closing(sqlite3.connect(copy)) as con:
                con.row_factory = sqlite3.Row
                current = {s: [dict(r) for r in con.execute(f"SELECT * FROM community_{s}")] for s in refresh_county.DATASETS}

            def as_county(source_id, rows):
                """Turn stored rows back into county records, as the API returns them."""
                out = []
                for r in rows:
                    if source_id == "crime":
                        out.append({"incident_id": r["incident_id"], "date": r["when"], "crimename1": f"Crime Against {r['against']}" if r["against"] else None,
                                    "crimename2": r["category"], "crimename3": r["detail"], "place": r["place"], "victims": r["victims"],
                                    "latitude": str(r["latitude"]), "longitude": str(r["longitude"])})
                    elif source_id == "permits":
                        out.append({"permitno": r["permitno"], "worktype": r["worktype"], "usecode": r["usecode"], "issueddate": r["issued"],
                                    "declaredvaluation": r["valuation"], "applicationtype": r["applicationtype"],
                                    "location": {"latitude": r["latitude"], "longitude": r["longitude"]}})
                    else:
                        out.append({"incident_id": r["incident_id"], "start_time": r["when"], "address": r["address"],
                                    "latitude": r["latitude"], "longitude": r["longitude"]})
                return out

            by_dataset = {spec[0]: s for s, spec in refresh_county.DATASETS.items()}
            new_crime = {"incident_id": "TEST1", "date": "2099-01-01", "crimename1": "Crime Against Property", "crimename2": "Theft",
                         "crimename3": "LARCENY", "place": "Street", "victims": "1", "latitude": "38.99", "longitude": "-77.03"}

            def good(dataset, column):
                records = as_county(by_dataset[dataset], current[by_dataset[dataset]])
                return records + ([new_crime] if by_dataset[dataset] == "crime" else [])

            report = refresh_county.refresh(copy, fetcher=good, updated=lambda d: "2099-01-01")
            self.assertTrue(report["replaced"])
            self.assertEqual(report["crime"]["rows_after"], len(current["crime"]) + 1)
            with closing(sqlite3.connect(copy)) as con:
                self.assertEqual(con.execute("SELECT COUNT(*) FROM community_crime").fetchone()[0], len(current["crime"]) + 1)
                self.assertIsNotNone(con.execute("SELECT retrieved_at FROM community_sources WHERE source_id='crime'").fetchone()[0])

            # The county renames a field: dates come back empty. Nothing may be replaced.
            def broken(dataset, column):
                records = good(dataset, column)
                if by_dataset[dataset] == "crime":
                    records = [dict(r, date=None) for r in records]
                return records
            before = copy.read_bytes()
            report = refresh_county.refresh(copy, fetcher=broken, updated=lambda d: "2099-01-01")
            self.assertFalse(report["replaced"])
            self.assertTrue(report["crime"]["problems"])
            self.assertEqual(copy.read_bytes(), before)


class AttachPlacesTests(unittest.TestCase):
    LOOKUP = {"node/1": {"osm_ref": "node/1", "name": "Ikko Sushi", "latitude": 38.99, "longitude": -77.02,
                         "address": "8211 Georgia Avenue, Silver Spring", "address_basis": "listing"},
              "way/2": {"osm_ref": "way/2", "name": "Spring Garden", "latitude": 38.98, "longitude": -77.03,
                        "address": None, "address_basis": None}}

    def run_attach(self, rows, sql):
        with patch.object(main, "_place_lookup", side_effect=lambda urls: {r: self.LOOKUP[r] for r in map(main._osm_ref, urls) if r in self.LOOKUP}):
            return main._attach_places(rows, sql)

    def test_listed_places_get_address_and_location_and_placeholders_go(self):
        # The tester's query shape: cuisine from the partner table, a NULL address placeholder.
        rows = [{"name": "Ikko Sushi", "cuisine": "sushi", "address_placeholder": None, "source_url": "https://www.openstreetmap.org/node/1"},
                {"name": "Spring Garden", "cuisine": "asian", "address_placeholder": None, "source_url": "https://www.openstreetmap.org/way/2"}]
        sql = "SELECT name, cuisine, NULL AS address_placeholder, source_url FROM community_businesses WHERE cuisine LIKE '%asian%'"
        enriched, locations = self.run_attach(rows, sql)
        self.assertEqual(enriched[0]["address"], "8211 Georgia Avenue, Silver Spring")
        self.assertNotIn("address_placeholder", enriched[0])
        self.assertIsNone(enriched[1]["address"])  # no mapped address: not invented
        self.assertEqual(locations[0]["latitude"], 38.99)
        self.assertEqual(locations[1]["name"], "Spring Garden")  # still mappable

    def test_grouped_rows_never_get_one_places_address(self):
        rows = [{"category": "restaurant", "listing_count": 43, "source_url": "https://www.openstreetmap.org/node/1"}]
        for sql in ["SELECT category, COUNT(*) AS listing_count, MIN(source_url) AS source_url FROM businesses GROUP BY category",
                    "SELECT COUNT(*) AS listing_count, MIN(source_url) AS source_url FROM businesses",
                    "SELECT GROUP_CONCAT(name) AS names, MIN(b.source_url) AS source_url FROM businesses b"]:
            enriched, locations = self.run_attach(rows, sql)
            self.assertEqual(enriched, rows, sql)
            self.assertIsNone(locations, sql)

    def test_rows_with_their_own_coordinates_are_mappable(self):
        rows = [{"name": "Silver Spring", "latitude": 38.9939, "longitude": -77.0310, "source_url": "https://www.openstreetmap.org/copyright"}]
        enriched, locations = self.run_attach(rows, "SELECT name, latitude, longitude, source_url FROM community_stations")
        self.assertEqual(locations[0]["latitude"], 38.9939)

    def test_supporting_data_carries_aligned_locations(self):
        rows = [{"name": "Ikko Sushi", "source_url": "https://www.openstreetmap.org/node/1"}]
        enriched, locations = self.run_attach(rows, "SELECT name, source_url FROM businesses")
        data = main._supporting_data(enriched, locations)
        self.assertEqual(len(data["locations"]), len(data["rows"]))
        self.assertIn("Address", data["columns"])
        self.assertNotIn("Address basis", data["columns"])  # provenance stays out of the table

    def test_real_database_lookup_when_built(self):
        with closing(sqlite3.connect(DB)) as con:
            if not con.execute("SELECT 1 FROM sqlite_master WHERE name='place_locations'").fetchone():
                self.skipTest("place_locations not built in this database")
            ref, lat = con.execute("SELECT osm_ref, latitude FROM place_locations LIMIT 1").fetchone()
        self.assertEqual(main._place_lookup(["https://www.openstreetmap.org/" + ref])[ref]["latitude"], lat)


class ListingDetailsTests(unittest.TestCase):
    """A count's own places, listed and ringed on the map, must be the set counted."""

    @unittest.skipUnless(DB.exists(), "built database not present")
    def test_labelled_count_lists_exactly_the_places_counted(self):
        where = ("osm_amenity = 'restaurant' AND geoid IN (SELECT geoid FROM places "
                 "WHERE LOWER(name) = LOWER('Fenton Village'))")
        sql = ("SELECT 'Restaurants (OSM amenity=restaurant) in Fenton Village' AS measure, "
               "COUNT(*) AS listing_count, MIN(source_url) AS source_url FROM businesses WHERE " + where)
        with closing(sqlite3.connect(DB)) as con:
            expected = con.execute("SELECT COUNT(*) FROM businesses WHERE " + where).fetchone()[0]
        details = main._listing_details(sql)
        self.assertEqual(len(details["rows"]), expected)
        self.assertFalse(details["truncated"])
        self.assertTrue(all("website" in row and "opening_hours" in row for row in details["rows"]))

    @unittest.skipUnless(DB.exists(), "built database not present")
    def test_aliased_table_and_distinct_area_subquery_still_list(self):
        sql = ("SELECT COUNT(*) AS restaurant_listing_count, MIN(b.source_url) AS source_url FROM businesses b "
               "WHERE b.osm_amenity = 'restaurant' AND b.geoid IN (SELECT DISTINCT p.geoid FROM places p "
               "WHERE LOWER(p.name) = LOWER('Fenton Village'))")
        rows, _ = main._run_query(sql)
        details = main._listing_details(sql, rows)
        self.assertEqual(len(details["rows"]), rows[0]["restaurant_listing_count"])

    @unittest.skipUnless(DB.exists(), "built database not present")
    def test_list_that_disagrees_with_the_returned_count_is_dropped(self):
        sql = "SELECT COUNT(*) AS listing_count FROM businesses WHERE osm_shop = 'books'"
        self.assertIsNone(main._listing_details(sql, [{"listing_count": 999999}]))

    def test_counts_that_could_list_a_different_set_are_refused(self):
        for sql in (
            "SELECT COUNT(DISTINCT name) FROM businesses WHERE osm_shop = 'books'",
            "SELECT (SELECT COUNT(*) FROM businesses WHERE osm_shop = 'books') AS a",
            "SELECT category, COUNT(*) FROM businesses WHERE geoid = '1' GROUP BY category",
            "SELECT COUNT(*) FROM businesses b JOIN places p ON p.geoid = b.geoid WHERE p.name = 'x'",
            "SELECT COUNT(*) AS a, COUNT(*) AS b FROM businesses WHERE osm_shop = 'books'",
        ):
            self.assertIsNone(main._listing_details(sql), sql)


class PlainLabelTests(unittest.TestCase):
    def test_column_labels_keep_acronyms_and_drop_jargon(self):
        data = main._supporting_data([{
            "measure": "Female residents by Census sex (not gender identity), Silver Spring CDP",
            "female_count": 41406, "female_margin_of_error": 1495, "acs_vintage": "ACS 2020-2024"}])
        self.assertEqual(data["columns"], ["Measure", "Female residents (Census sex)",
                                           "Margin of error (±)", "Census survey years"])
        self.assertNotIn("CDP", data["rows"][0][0])
        restaurants = main._supporting_data([{
            "measure": "Restaurants (OSM amenity=restaurant) in Fenton Village", "listing_count": 43}])
        self.assertEqual(restaurants["rows"][0], ["Restaurants (OpenStreetMap listings) in Fenton Village", "43"])


class ModelCallTests(unittest.TestCase):
    def fake_client(self, stop_reason, blocks):
        response = SimpleNamespace(stop_reason=stop_reason, content=blocks)
        calls = []
        client = SimpleNamespace(messages=SimpleNamespace(create=lambda **kw: calls.append(kw) or response))
        return client, calls

    def test_cut_off_response_is_never_used(self):
        client, _ = self.fake_client("max_tokens", [SimpleNamespace(type="text", text="SELECT name FROM busi")])
        with patch.object(main, "client", client):
            with self.assertRaises(main.ModelTruncated):
                main._ask_claude("prompt", max_tokens=10)

    def test_schema_prefix_is_cached_and_effort_is_set(self):
        client, calls = self.fake_client("end_turn", [SimpleNamespace(type="thinking", thinking=""), SimpleNamespace(type="text", text="SELECT 1")])
        with patch.object(main, "client", client):
            self.assertEqual(main._ask_claude("SCHEMA\n\nUser question: q", max_tokens=8000, effort="medium", cache_prefix="SCHEMA\n\n"), "SELECT 1")
        content = calls[0]["messages"][0]["content"]
        self.assertEqual(content[0], {"type": "text", "text": "SCHEMA\n\n", "cache_control": {"type": "ephemeral"}})
        self.assertEqual(content[1]["text"], "User question: q")
        self.assertEqual(calls[0]["output_config"], {"effort": "medium"})

    def test_truncated_sql_is_reported_plainly_not_as_unreachable(self):
        with patch.object(main, "_ask_claude", side_effect=main.ModelTruncated("cut")), patch.object(main, "_log_gap") as log:
            result = main.ask(main.Question(question="show me asian restaurants and their addresses"))
        self.assertNotIn("RuntimeError", result["answer"])
        self.assertIn("one thing at a time", result["answer"])
        self.assertEqual(log.call_args[0][1], "model_truncated")


if __name__ == "__main__":
    unittest.main()


class DowntownTests(unittest.TestCase):
    """'Downtown Silver Spring' is the official plan area, not one tract (Nov 29)."""

    def test_the_prompt_defines_downtown_as_the_plan_area(self):
        from answers.schema import SCHEMA_DESCRIPTION
        self.assertIn("places.name = 'Silver Spring Downtown'", SCHEMA_DESCRIPTION)
        self.assertNotIn('"downtown Silver Spring", "SS"', SCHEMA_DESCRIPTION)

    def test_the_plan_area_covers_more_than_the_point(self):
        import sqlite3
        from answers import main
        con = sqlite3.connect(f"file:{main.DATABASE_PATH}?mode=ro", uri=True)
        tracts = lambda name: {r[0] for r in con.execute("SELECT geoid FROM places WHERE name = ?", (name,))}
        downtown, point = tracts("Silver Spring Downtown"), tracts("Downtown Silver Spring")
        con.close()
        self.assertGreater(len(downtown), 1)
        self.assertTrue(point < downtown)


class SharedNames(unittest.TestCase):
    """The map's Google Maps link needs to know when a name is shared (a chain)."""

    def test_businesses_flag_names_used_more_than_once(self):
        from answers import main
        points = main.businesses()
        flags = {p["name"]: p["name_shared"] for p in points if p.get("name")}
        self.assertTrue(flags.get("7-Eleven"))
        self.assertTrue(all(isinstance(p["name_shared"], bool) for p in points))
        self.assertTrue(any(not v for v in flags.values()))
