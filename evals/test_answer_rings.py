"""The places behind decision (supply) answers and grouped counts reach the map."""
import unittest

from answers import area_profile, main

FENTON = ("SELECT geoid FROM places WHERE LOWER(name) = LOWER('Fenton Village')")
CAFES_BARS = ("SELECT category, COUNT(*) AS count FROM businesses WHERE osm_amenity IN ('cafe', 'bar') "
              f"AND geoid IN ({FENTON}) GROUP BY category")


def fenton_geoids():
    rows, _ = main._run_query(FENTON)
    return [r["geoid"] for r in rows]


class SupplyAnswers(unittest.TestCase):
    def run_supply(self, listing_sql, selected=None, name=None):
        sql = area_profile.supply_sql(listing_sql, "bookstores", selected, name, per=10000)
        rows, executed = main._run_query(sql)
        return main._listing_details(executed, rows), rows

    def test_asked_area_places_are_listed_and_match_the_count(self):
        details, rows = self.run_supply("SELECT geoid, name, source_url FROM businesses WHERE osm_shop = 'books'",
                                        fenton_geoids(), "Fenton Village")
        own = next(r for r in rows if r["area"] == "Fenton Village" and not r["geoid"])
        self.assertEqual(len(details["rows"]), own["listing_count"])
        self.assertTrue(all(r["latitude"] and r["longitude"] for r in details["rows"]))
        self.assertTrue(set(r["geoid"] for r in details["rows"]) <= set(fenton_geoids()))

    def test_no_area_lists_every_silver_spring_listing(self):
        details, rows = self.run_supply("SELECT geoid, name, source_url FROM businesses WHERE osm_shop = 'books'")
        total = next(r for r in rows if r["area"] == "Silver Spring (all 19 areas)")
        self.assertEqual(len(details["rows"]), total["listing_count"])

    def test_recount_that_disagrees_lists_nothing(self):
        details, rows = self.run_supply("SELECT geoid, name, source_url FROM businesses WHERE osm_shop = 'books'",
                                        fenton_geoids(), "Fenton Village")
        rows = [dict(r, listing_count=(r["listing_count"] or 0) + 1) if r["geoid"] else r for r in rows]
        sql = area_profile.supply_sql("SELECT geoid, name, source_url FROM businesses WHERE osm_shop = 'books'",
                                      "bookstores", fenton_geoids(), "Fenton Village", per=10000)
        self.assertEqual(main._listing_details(sql, rows)["rows"], [])


class GroupedCounts(unittest.TestCase):
    def test_grouped_count_lists_the_sum_of_its_groups(self):
        rows, _ = main._run_query(CAFES_BARS)
        details = main._listing_details(CAFES_BARS, rows)
        self.assertEqual(len(details["rows"]), sum(r["count"] for r in rows))

    def test_limited_groups_list_nothing(self):
        sql = CAFES_BARS + " ORDER BY count DESC LIMIT 1"
        rows, _ = main._run_query(sql)
        self.assertIsNone(main._listing_details(sql, rows))


if __name__ == "__main__":
    unittest.main()
