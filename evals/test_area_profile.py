"""The code-built neighborhood profile for decision questions."""
import sqlite3
import unittest
from pathlib import Path

from answers import area_profile, main
from answers.insight_context import SILVER_SPRING_TRACTS

DB = Path(main.DATABASE_PATH)


def rows(sql):
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in con.execute(sql)]
    finally:
        con.close()


class ParseTests(unittest.TestCase):
    def test_no_profile_line(self):
        text = "SELECT 1"
        self.assertEqual(area_profile.parse_profile(text), (text, None))

    def test_bare_profile_line_is_removed(self):
        text, request = area_profile.parse_profile("SELECT 1\n-- profile\n-- evidence: x\nSELECT 2")
        self.assertEqual(request, {"name": None, "area_sql": None})
        self.assertNotIn("profile", text)
        self.assertIn("-- evidence: x\nSELECT 2", text)

    def test_named_area_with_query(self):
        _, request = area_profile.parse_profile(
            "SELECT 1\n-- profile: Long Branch: SELECT geoid FROM places WHERE name = 'Long Branch'")
        self.assertEqual(request["name"], "Long Branch")
        self.assertEqual(request["area_sql"], "SELECT geoid FROM places WHERE name = 'Long Branch'")


@unittest.skipUnless(DB.exists(), "database not built")
class ProfileQueryTests(unittest.TestCase):
    def test_all_of_silver_spring(self):
        out = rows(area_profile.profile_sql())
        self.assertEqual(len(out), len(SILVER_SPRING_TRACTS) + 1)
        total = out[-1]
        self.assertEqual(total["area"], "Silver Spring (all 19 areas)")
        # The benchmark is the same tracts as the rows above it.
        self.assertEqual(total["residents"], sum(r["residents"] for r in out[:-1]))
        self.assertIsNone(total["median_household_income"])  # medians do not add up

    def test_area_inside_silver_spring_is_compared_with_the_rest(self):
        selected = list(SILVER_SPRING_TRACTS[:3])
        out = rows(area_profile.profile_sql(selected, "Test area"))
        labels = [r["area"] for r in out]
        self.assertIn("Test area", labels)
        self.assertEqual(labels[-1], "Rest of Silver Spring")
        everything = rows(area_profile.profile_sql())[-1]["residents"]
        self.assertEqual(out[-2]["residents"] + out[-1]["residents"], everything)

    def test_outside_area_has_unknown_transit_and_crime_not_zero(self):
        outside = [r["geoid"] for r in rows(
            "SELECT geoid FROM tract_data WHERE geoid NOT IN (%s) LIMIT 2"
            % ",".join(f"'{g}'" for g in SILVER_SPRING_TRACTS))]
        out = rows(area_profile.profile_sql(outside, "Elsewhere"))
        self.assertEqual(out[-1]["area"], "Silver Spring (all 19 areas)")
        for row in out[:-1]:
            self.assertIsNone(row["bus_stops"])
            self.assertIsNone(row["crime_incidents_last_12_months_per_1000_residents"])

    def test_profile_passes_the_sql_guard(self):
        result, _ = main._run_query(area_profile.profile_sql())
        self.assertEqual(len(result), len(SILVER_SPRING_TRACTS) + 1)


@unittest.skipUnless(DB.exists(), "database not built")
class RunProfileTests(unittest.TestCase):
    def test_bad_area_query_falls_back_to_all_of_silver_spring(self):
        found = main._run_profile("q", {"name": "X", "area_sql": "SELECT geoid FROM no_such_table"})
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["rows"][-1]["area"], "Silver Spring (all 19 areas)")

    def test_named_area_resolves_through_places(self):
        found = main._run_profile("q", {"name": "Long Branch",
                                        "area_sql": "SELECT geoid FROM places WHERE name = 'Long Branch'"})
        self.assertEqual(found[0]["rows"][-1]["area"], "Rest of Silver Spring")

    def test_guidance_reaches_the_query_prompt(self):
        from answers import insight_context
        self.assertIn("-- profile", insight_context.schema_context(DB))


if __name__ == "__main__":
    unittest.main()


class AskedAreaName(unittest.TestCase):
    """A one-tract area is labelled with the name the user asked about."""
    OUTSIDE = ["24031701703"]  # Takoma/Langley planning area, outside Silver Spring

    def rows(self, sql):
        from answers import main
        rows, _ = main._run_query(sql)
        return rows

    def test_profile_row_uses_the_asked_name(self):
        from answers import area_profile
        rows = self.rows(area_profile.profile_sql(self.OUTSIDE, "Takoma/Langley"))
        self.assertEqual(rows[0]["area"], "Takoma/Langley")
        self.assertEqual(rows[0]["geoid"], "24031701703")
        self.assertEqual(rows[-1]["area"], "Silver Spring (all 19 areas)")

    def test_supply_row_uses_the_asked_name(self):
        from answers import area_profile
        listing = "SELECT geoid, name, source_url FROM businesses WHERE category IN ('cafe')"
        rows = self.rows(area_profile.supply_sql(listing, "cafes", self.OUTSIDE, "Takoma/Langley"))
        self.assertEqual(rows[0]["area"], "Takoma/Langley")

    def test_several_tracts_keep_their_own_names(self):
        from answers import area_profile
        from answers import main
        geoids = [r["geoid"] for r in self.rows("SELECT geoid FROM places WHERE name = 'Fenton Village'")]
        self.assertGreater(len(geoids), 1)
        rows = self.rows(area_profile.profile_sql(geoids, "Fenton Village"))
        self.assertTrue(all(r["area"] != "Fenton Village" for r in rows[:len(geoids)]))
        self.assertIn("Fenton Village", [r["area"] for r in rows])

    def test_map_can_fetch_specific_tracts(self):
        from answers import main
        features = main.tracts(geoids="24031701703,not-a-geoid")["features"]
        self.assertEqual([f["properties"]["geoid"] for f in features], ["24031701703"])
        self.assertEqual(len(main.tracts()["features"]), 19)
