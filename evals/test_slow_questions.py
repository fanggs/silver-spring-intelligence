"""Speed fixes for slow questions (Nov 29): the code-built supply count for
decision questions, and two common query errors fixed in code instead of a
second model call.

Run: python -m unittest discover -s evals -p 'test_*.py' -v
No network: the model is replaced with stubs.
"""
import sqlite3
import unittest
from unittest.mock import patch

from answers import area_profile, main
from answers.community_context import schema_context

SS = "', '".join(main.SILVER_SPRING_GEOIDS)


class WhenColumnTests(unittest.TestCase):
    def test_bare_when_column_is_quoted_everywhere_it_is_a_value(self):
        sql = ("SELECT strftime('%Y', when) AS year, COUNT(DISTINCT incident_id) AS n, MIN(when) AS first, "
               "MIN(source_url) AS source_url FROM community_crime WHERE when >= '2019-01-01' "
               "AND category = 'Robbery' GROUP BY year ORDER BY year")
        fixed = main._quote_when_column(sql)
        self.assertNotIn("(when", fixed)
        self.assertIn('strftime(\'%Y\', "when")', fixed)
        self.assertIn('WHERE "when" >=', fixed)
        rows, _ = main._run_query(fixed)
        self.assertTrue(rows)

    def test_case_when_keyword_is_left_alone(self):
        sql = ("SELECT SUM(CASE WHEN when >= '2025-01-01' THEN 1 ELSE 0 END) AS n, "
               "MIN(source_url) AS source_url FROM community_ped_struck")
        fixed = main._quote_when_column(sql)
        self.assertIn('CASE WHEN "when" >=', fixed)
        main._run_query(fixed)

    def test_other_tables_are_untouched(self):
        sql = "SELECT CASE WHEN population_count > 0 THEN 1 END AS x FROM tract_data"
        self.assertEqual(main._quote_when_column(sql), sql)

    def test_the_schema_tells_the_model_to_quote_it(self):
        text = schema_context(main.DATABASE_PATH)
        self.assertIn('"when" TEXT', text)


class SeparateStatementsTests(unittest.TestCase):
    def test_two_queries_back_to_back_become_main_and_evidence(self):
        sql = (f"SELECT COUNT(*) AS cafes, MIN(source_url) AS source_url FROM businesses "
               f"WHERE osm_amenity = 'cafe' AND geoid IN ('{SS}')\n\n"
               "-- county benchmark\n"
               "SELECT COUNT(*) AS cafes, MIN(source_url) AS source_url FROM businesses WHERE osm_amenity = 'cafe'")
        with self.assertRaises(sqlite3.Error):
            main._run_query(sql)
        main_sql, extra = main._separate_statements(sql)
        self.assertTrue(main_sql.startswith("SELECT COUNT(*)"))
        self.assertIn(f"'{main.SILVER_SPRING_GEOIDS[0]}'", main_sql)
        self.assertEqual(len(extra), 1)
        self.assertEqual(extra[0][0], "county benchmark")
        self.assertNotIn(SS, extra[0][1])

    def test_a_cte_and_sub_selects_are_never_split(self):
        sql = ("WITH c AS (\nSELECT geoid FROM tract_data\n)\n"
               "SELECT COUNT(*) AS n, MIN(source_url) AS source_url FROM tract_data\n"
               "WHERE geoid IN (\nSELECT geoid FROM c\n)")
        self.assertIsNone(main._separate_statements(sql))

    def test_a_placeholder_with_no_table_is_dropped(self):
        sql = (f"SELECT COUNT(*) AS n, MIN(source_url) AS source_url FROM tract_data WHERE geoid IN ('{SS}')\n\n"
               "SELECT 'profile placeholder'")
        self.assertIsNone(main._separate_statements(sql))

    def test_the_pipeline_answers_without_a_second_query_call(self):
        sql = (f"SELECT COUNT(*) AS cafe_listings, MIN(source_url) AS source_url FROM businesses "
               f"WHERE osm_amenity = 'cafe' AND geoid IN ('{SS}')\n\n"
               "SELECT COUNT(*) AS cafe_listings, MIN(source_url) AS source_url FROM businesses "
               "WHERE osm_amenity = 'cafe'")
        replies = iter([sql, "Silver Spring has [[calc: 1 * 1]] note."])
        calls = []

        def fake(prompt, **kwargs):
            calls.append(kwargs.get("stage"))
            return next(replies)
        with patch.object(main, "_ask_claude", side_effect=fake), patch.object(main, "_log_gap"):
            result = main._answer_question(main.Question(question="How many cafes are in Silver Spring?"))
        self.assertEqual(calls.count("query_model"), 1)
        self.assertNotIn("couldn't", result.get("summary") or "")
        self.assertEqual(len(result["evidence"]), 1)


class SurveyNameTests(unittest.TestCase):
    def test_five_year_survey_name_is_not_a_figure(self):
        rows = [{"foreign_born_pct": 33.9, "acs_vintage": "ACS 2020-2024"}]
        self.assertTrue(main._uses_returned_numbers(
            "About 33.9% of residents were born outside the US, based on the ACS 2020-2024 five-year estimate.",
            rows))

    def test_a_date_window_the_query_used_is_scope_not_a_figure(self):
        rows = [{"crime_per_1000": 31.02}]
        sql = "SELECT 1 FROM community_crime WHERE \"when\" > date('2026-11-01', '-12 months')"
        self.assertTrue(main._uses_returned_numbers(
            "Long Branch had 31.02 incidents per 1,000 residents over the last 12 months.", rows, sql))
        self.assertFalse(main._uses_returned_numbers(
            "Long Branch had 31.02 incidents per 1,000 residents over the last 12 months.", rows,
            "SELECT 1 FROM community_crime"))

    def test_other_word_numbers_still_fail(self):
        rows = [{"foreign_born_pct": 33.9}]
        self.assertFalse(main._uses_returned_numbers("Five areas are above 33.9%.", rows))


class SupplyLineTests(unittest.TestCase):
    LISTING = "SELECT geoid, name, source_url FROM businesses WHERE osm_shop = 'books'"
    FENTON = "SELECT geoid FROM places WHERE LOWER(name) = LOWER('Fenton Village')"

    def test_parse_takes_the_line_and_leaves_the_rest(self):
        text = f"-- supply: bookstores: {self.LISTING}\n-- profile: Fenton Village: {self.FENTON}"
        rest, request = area_profile.parse_supply(text)
        self.assertEqual(request, {"label": "bookstores", "listing_sql": self.LISTING})
        self.assertTrue(rest.startswith("-- profile: Fenton Village"))

    def test_parse_follows_a_select_over_several_lines(self):
        text = ("-- supply: pharmacies: SELECT geoid, name, source_url\nFROM businesses\n"
                "WHERE category LIKE '%pharm%'\n-- profile")
        rest, request = area_profile.parse_supply(text)
        self.assertIn("WHERE category LIKE '%pharm%'", request["listing_sql"])
        self.assertEqual(rest, "-- profile")

    def test_a_label_containing_with_is_not_cut(self):
        _, request = area_profile.parse_supply(f"-- supply: shops with books: {self.LISTING}")
        self.assertEqual(request["label"], "shops with books")

    def test_area_and_rest_of_silver_spring_use_the_same_tracts_as_the_count(self):
        area = main._profile_area("q", {"name": "Fenton Village", "area_sql": self.FENTON})
        rows, _ = main._run_query(main._supply_sql("q", {"label": "bookstores", "listing_sql": self.LISTING}, area))
        by_area = {r["area"]: r for r in rows}
        total, rest = by_area["Fenton Village"], by_area["Rest of Silver Spring"]
        self.assertEqual(total["listing_count"], sum(r["listing_count"] for r in rows if r["geoid"]))
        self.assertEqual(total["residents"] + rest["residents"],
                         sum(r["population_count"] for r in main._run_query(
                             f"SELECT population_count, source_url FROM tract_data WHERE geoid IN ('{SS}')")[0]))
        # Small rates switch to per 10,000 so none rounds to 0.
        self.assertIn("listings_per_10000_residents", total)

    def test_an_unnamed_area_takes_its_name_from_the_query(self):
        selected, name = main._profile_area("q", {"name": None, "area_sql": self.FENTON})
        self.assertEqual(name, "Fenton Village")
        self.assertTrue(selected)

    def test_every_silver_spring_area_without_a_named_area(self):
        rows, _ = main._run_query(main._supply_sql(
            "q", {"label": "laundromats", "listing_sql": "SELECT geoid, name, source_url FROM businesses "
                                                          "WHERE category LIKE '%laundr%'"}, (None, None)))
        self.assertEqual(len(rows), len(main.SILVER_SPRING_GEOIDS) + 1)
        self.assertEqual(rows[-1]["area"], "Silver Spring (all 19 areas)")

    def test_a_listing_select_that_fails_is_dropped(self):
        self.assertIsNone(main._supply_sql("q", {"label": "x", "listing_sql": "SELECT nope FROM nowhere"}, (None, None)))

    def test_pipeline_uses_the_supply_count_as_the_main_result(self):
        reply = f"-- supply: bookstores: {self.LISTING}\n-- profile: Fenton Village: {self.FENTON}"
        replies = iter([reply, "Yes: Fenton Village has 2 bookstore listings."])
        with patch.object(main, "_ask_claude", side_effect=lambda *a, **k: next(replies)), \
             patch.object(main, "_log_gap"):
            result = main._answer_question(main.Question(question="Should I open a bookstore in Fenton Village?"))
        self.assertIn("listing_count", result["sql"])
        self.assertEqual([e["label"] for e in result["evidence"]], [area_profile.PROFILE_LABEL])
        self.assertTrue(result["summary"].startswith("Yes"))


if __name__ == "__main__":
    unittest.main()


class ZeroRecordsTests(unittest.TestCase):
    """An empty result over records means 0, not 'No data matched' (Nov 29)."""
    BOWLING = ("SELECT category, COUNT(*) AS listing_count, MIN(source_url) AS source_url FROM businesses "
               "WHERE category LIKE '%bowl%' AND geoid IN (SELECT geoid FROM places WHERE "
               "LOWER(name) = LOWER('Fenton Village')) GROUP BY category")

    def ask(self, sql, answer="No bowling alleys are in the data for Fenton Village: 0 mapped listings."):
        replies = iter([sql, answer])
        prompts = []

        def fake(prompt, **kwargs):
            prompts.append(prompt)
            return next(replies)
        with patch.object(main, "_ask_claude", side_effect=fake), patch.object(main, "_log_gap"):
            result = main._answer_question(main.Question(question="How many bowling alleys are in Fenton Village?"))
        return result, prompts

    def test_records_that_match_nothing_are_a_zero(self):
        result, prompts = self.ask(self.BOWLING)
        self.assertTrue(result["summary"].startswith("No bowling alleys"))
        self.assertIn("matching_records is 0", prompts[-1])
        self.assertIn("'%bowl%'", prompts[-1])

    def test_an_empty_estimate_lookup_is_not_a_zero(self):
        result, _ = self.ask("SELECT estimate, geoid FROM acs_measures WHERE measure = 'no_such_measure'")
        self.assertIn("No data matched", result.get("answer") or "")

    def test_a_place_that_does_not_exist_is_named(self):
        sql = self.BOWLING.replace("Fenton Village", "Atlantis Heights")
        result, _ = self.ask(sql)
        self.assertIn("Atlantis Heights", result.get("answer") or "")

    def test_helpers(self):
        self.assertTrue(main._counts_records_only(self.BOWLING))
        self.assertFalse(main._counts_records_only(
            "SELECT COUNT(*) FROM businesses b JOIN tract_data t ON t.geoid = b.geoid"))
        self.assertFalse(main._counts_records_only(self.BOWLING + " HAVING COUNT(*) > 2"))
        self.assertEqual(main._missing_places(self.BOWLING), [])

    def test_a_pattern_count_is_not_called_business_listings(self):
        sql = ("SELECT COUNT(*) AS listing_count, MIN(source_url) AS source_url FROM businesses "
               "WHERE category LIKE '%bowl%'")
        self.assertIsNone(main._single_listing_count("How many bowling alleys are there?", sql,
                                                     [{"listing_count": 0, "source_url": None}]))


class SupplyHeadlineTests(unittest.TestCase):
    """A code-written headline from the supply rows, shown before the answer (Nov 29)."""
    FENTON = "SELECT geoid FROM places WHERE LOWER(name) = LOWER('Fenton Village')"

    def rows(self, label, listing, area):
        request = {"label": label, "listing_sql": listing}
        rows, _ = main._run_query(main._supply_sql("q", request, area))
        return request, rows

    def test_one_area_against_the_rest_with_only_row_values(self):
        area = main._profile_area("q", {"name": "Fenton Village", "area_sql": self.FENTON})
        request, rows = self.rows("bookstores (osm_shop='books')",
                                  "SELECT geoid, name, source_url FROM businesses WHERE osm_shop = 'books'", area)
        headline = main._supply_headline(request, area, rows)
        self.assertTrue(headline.startswith("Fenton Village: "))
        self.assertIn("for bookstores", headline)
        self.assertIn("the rest of Silver Spring", headline)
        self.assertTrue(main._uses_returned_numbers(headline, rows, claims=False))

    def test_every_area(self):
        request, rows = self.rows("laundromats", "SELECT geoid, name, source_url FROM businesses "
                                                 "WHERE category LIKE '%laundr%'", (None, None))
        headline = main._supply_headline(request, (None, None), rows)
        self.assertTrue(headline.startswith("Silver Spring: "))
        self.assertIn("most per resident in", headline)

    def test_a_label_with_digits_gives_no_headline(self):
        request, rows = self.rows("top 5 shops", "SELECT geoid, name, source_url FROM businesses "
                                                 "WHERE osm_shop = 'books'", (None, None))
        self.assertIsNone(main._supply_headline(request, (None, None), rows))

    def test_the_stream_preview_carries_it(self):
        reply = ("-- supply: bookstores: SELECT geoid, name, source_url FROM businesses WHERE osm_shop = 'books'\n"
                 f"-- profile: Fenton Village: {self.FENTON}")
        replies = iter([reply, "Maybe: Fenton Village has 2 bookstore listings."])
        events = []
        token = main.progress_listener.set(events.append)
        try:
            with patch.object(main, "_ask_claude", side_effect=lambda *a, **k: next(replies)), \
                 patch.object(main, "_log_gap"):
                main._answer_question(main.Question(question="Should I open a bookstore in Fenton Village?"))
        finally:
            main.progress_listener.reset(token)
        preview = next(e["preview"] for e in events if e.get("stage") == "answer")
        self.assertTrue(preview["headline"].startswith("Fenton Village: 2 mapped listings for bookstores"))
