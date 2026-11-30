"""Lookups get a benchmark; Census differences inside the margin of error are called ties."""
import unittest

from answers import main, reliability


def unemployment(area, unemployed, u_moe, labor, l_moe):
    return {"tract_name": area, "unemployed_count": unemployed, "unemployed_moe": u_moe,
            "civilian_labor_force_count": labor, "civilian_labor_force_moe": l_moe,
            "unemployment_pct": round(100 * unemployed / labor, 2)}


class MarginOfError(unittest.TestCase):
    def test_proportion_formula_matches_census_handbook(self):
        # ACS handbook worked example: 2,500 +/- 400 of 10,000 +/- 1,000 -> 0.25 +/- 0.03
        self.assertAlmostEqual(reliability.proportion_moe(2500, 400, 10000, 1000), 0.0312, places=3)

    def test_ranking_inside_the_margin_is_a_tie(self):
        rows = [unemployment("A", 274, 204, 2750, 510), unemployment("B", 333, 187, 3347, 530),
                unemployment("C", 40, 20, 4000, 300)]
        text, numbers = reliability.tie_facts(rows)
        self.assertIn("A has the highest estimate, but 1 other area(s) are statistically tied", text)
        self.assertIn("B", text)
        self.assertIn(1.0, numbers)

    def test_clear_leader_is_called_significant(self):
        rows = [unemployment("A", 900, 50, 3000, 100), unemployment("B", 90, 30, 3000, 100),
                unemployment("C", 60, 20, 3000, 100)]
        text, _ = reliability.tie_facts(rows)
        self.assertIn("A has the highest unemployment pct, and it is statistically significant", text)

    def test_two_areas_within_the_margin_are_similar(self):
        rows = [{"area": "X", "female_count": 5000, "female_margin_of_error": 400},
                {"area": "Y", "female_count": 5200, "female_margin_of_error": 450}]
        text, _ = reliability.tie_facts(rows)
        self.assertIn("NOT statistically significant", text)

    def test_rows_without_margins_add_nothing(self):
        self.assertEqual(reliability.tie_facts([{"area": "X", "rate": 1.0}, {"area": "Y", "rate": 2.0}]), ("", set()))

    def test_rate_must_be_built_from_the_estimates(self):
        # A rate that is not num/den of the returned estimates is not tested.
        rows = [unemployment("A", 274, 204, 2750, 510), unemployment("B", 333, 187, 3347, 530)]
        for row in rows:
            row["unemployment_pct"] = 50.0
        self.assertEqual(reliability.measured(rows), ([], None))


class MarginsFromTheDatabase(unittest.TestCase):
    """The tie check finds margins itself, whatever columns the model chose."""
    SQL = ("SELECT u.geoid, t.tract_name, u.estimate AS unemployed_count, l.estimate AS civilian_labor_force, "
           "ROUND(100.0 * u.estimate / l.estimate, 2) AS unemployment_pct FROM acs_measures u "
           "JOIN acs_measures l ON l.geoid = u.geoid AND l.geography_type = 'tract' AND l.measure = 'civilian_labor_force' "
           "AND l.acs_vintage = u.acs_vintage JOIN tract_data t ON t.geoid = u.geoid "
           "WHERE u.geography_type = 'tract' AND u.measure = 'unemployed' AND u.acs_vintage = 'ACS 2020-2024' "
           "AND u.geoid IN ('24031701601', '24031702000', '24031702302', '24031702503')")

    def lookup(self, rows):
        import sqlite3
        from contextlib import closing
        with closing(sqlite3.connect(f"file:{main.DATABASE_PATH}?mode=ro", uri=True)) as con:
            return reliability.attach_margins(rows, con)

    def test_rate_without_margin_columns_is_still_checked(self):
        rows, _ = main._run_query(self.SQL)
        self.assertEqual(reliability.tie_facts(rows), ("", set()))
        text, _ = reliability.tie_facts(self.lookup(rows))
        self.assertIn("checked by code for unemployment pct", text)

    def test_misnamed_model_margin_is_replaced(self):
        rows, _ = main._run_query(self.SQL)
        for r in rows:
            r["unemployed_moe"] = 1  # wrong value the model might have returned
            r["labor_force_moe"] = 1  # cannot be paired with any column
        out = self.lookup(rows)
        self.assertNotIn("unemployed_moe", out[0])
        self.assertIn("unemployed_count_moe", out[0])
        self.assertIn("civilian_labor_force_moe", out[0])
        _, column = reliability.measured(out)
        self.assertEqual(column, "unemployment_pct")

    def test_values_that_are_not_census_estimates_get_nothing(self):
        rows, _ = main._run_query(self.SQL)
        for i, r in enumerate(rows):
            r["unemployed_count"] = 123456 + i
        out = self.lookup(rows)
        self.assertNotIn("unemployed_count_moe", out[0])

    def test_rows_without_geoid_are_unchanged(self):
        rows = [{"area": "A", "n": 5}, {"area": "B", "n": 6}]
        self.assertEqual(self.lookup(rows), rows)


class LookupBenchmark(unittest.TestCase):
    SQL = ("SELECT 'Restaurants' AS label, COUNT(*) AS listing_count, MIN(source_url) AS source_url "
           "FROM businesses WHERE osm_amenity = 'restaurant' AND geoid IN "
           "(SELECT geoid FROM places WHERE LOWER(name) = LOWER('Fenton Village'))")

    def test_count_in_an_area_gets_a_per_resident_benchmark_from_the_database(self):
        rows, _ = main._run_query(self.SQL)
        item, sentence = main._listing_benchmark("How many restaurants are in Fenton Village?", self.SQL, rows)
        own = next(r for r in item["rows"] if r["area"] == "Fenton Village")
        bench = next(r for r in item["rows"] if r["area"] == "Rest of Silver Spring")
        self.assertEqual(own["listing_count"], rows[0]["listing_count"])
        key = next(k for k in own if k.startswith("listings_per_"))
        self.assertIn(f"{own[key]:g}", sentence)
        self.assertIn(f"{bench[key]:g}", sentence)
        self.assertTrue(main._uses_returned_numbers(sentence, item["rows"]))

    def test_whole_silver_spring_count_has_no_benchmark(self):
        sql = ("SELECT COUNT(*) AS listing_count FROM businesses WHERE osm_amenity = 'restaurant' "
               f"AND geoid IN ({', '.join(repr(g) for g in main.SILVER_SPRING_GEOIDS)})")
        rows, _ = main._run_query(sql)
        self.assertIsNone(main._listing_benchmark("How many restaurants are in Silver Spring?", sql, rows))

    def test_or_filters_are_left_alone(self):
        sql = ("SELECT COUNT(*) AS listing_count FROM businesses WHERE osm_amenity = 'restaurant' "
               "OR osm_amenity = 'cafe' AND geoid = '24031702502'")
        self.assertIsNone(main._listing_benchmark("How many restaurants?", sql, [{"listing_count": 5}]))

    def test_recount_mismatch_shows_no_benchmark(self):
        rows, _ = main._run_query(self.SQL)
        wrong = [dict(rows[0], listing_count=rows[0]["listing_count"] + 1)]
        self.assertIsNone(main._listing_benchmark("How many restaurants are in Fenton Village?", self.SQL, wrong))


def supply(area, geoid, count):
    return {"area": area, "geoid": geoid, "listing_count": count}


class SparseSupply(unittest.TestCase):
    def test_none_mapped_anywhere_is_called_thin_data_not_a_gap(self):
        rows = [supply("T1", "1", 0), supply("Wheaton", None, 0), supply("Silver Spring (all 19 areas)", None, 0)]
        note = main._sparse_supply_note(rows)
        self.assertIn("under-mapped", note)
        self.assertNotRegex(note, r"\d")

    def test_one_tract_area_and_rest_with_one_listing_is_thin(self):
        self.assertIn("under-mapped", main._sparse_supply_note([supply("T1", "1", 0), supply("Rest of Silver Spring", None, 1)]))

    def test_enough_listings_add_nothing(self):
        rows = [supply("T1", "1", 2), supply("T2", "2", 1), supply("FV", None, 3), supply("Rest of Silver Spring", None, 1)]
        self.assertEqual(main._sparse_supply_note(rows), "")

    def test_listings_outside_silver_spring_count(self):
        rows = [supply("T1", "1", 4), supply("Silver Spring (all 19 areas)", None, 0)]
        self.assertEqual(main._sparse_supply_note(rows), "")


class CensusCount(unittest.TestCase):
    def test_sex_count_gives_margin_and_share(self):
        sql = "SELECT female_count, female_margin_of_error, population_count FROM place_data WHERE geoid = '2472450'"
        row = {"female_count": 41406, "female_margin_of_error": 1495, "population_count": 81462}
        sentence = main._place_count("How many people who identify as female live in Silver Spring?", sql, [row])
        self.assertIn("41,406", sentence)
        self.assertIn("±1,495", sentence)
        self.assertIn("50.8% of the 81,462 residents", sentence)

    def test_renamed_column_is_matched_by_value(self):
        sql = ("SELECT 'Female residents' AS measure, female_count AS female_estimate, "
               "female_margin_of_error AS margin_of_error FROM place_data WHERE geoid = '2472450'")
        rows, _ = main._run_query(sql)
        sentence = main._place_count("How many female residents live in Silver Spring?", sql, rows)
        self.assertIn(f"{rows[0]['female_estimate']:,}", sentence)
        self.assertIn(f"±{rows[0]['margin_of_error']:,}", sentence)
        self.assertIn("% of the", sentence)


if __name__ == "__main__":
    unittest.main()
