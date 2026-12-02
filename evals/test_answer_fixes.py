"""Periods of dated counts are stated; categories are exact; trimming keeps the area named."""
import unittest

from answers import main
from answers.community_context import schema_context
from answers.schema import SCHEMA_DESCRIPTION


class Period(unittest.TestCase):
    def test_multi_year_rows_get_a_period_note(self):
        rows = [{"area": "Long Branch", "incidents": 6735, "earliest_record": "2017-04-02", "latest_record": "2026-11-17"},
                {"area": "Rest of Silver Spring", "incidents": 41493, "earliest_record": "2017-04-02", "latest_record": "2026-11-22"}]
        text, numbers = main._period_note("SELECT ... FROM community_crime", rows)
        self.assertIn("2017-04-02 to 2026-11-22", text)
        self.assertIn("about 10 years", text)
        self.assertEqual(numbers, {10.0, 2017.0, 2026.0})

    def test_one_year_window_is_named_not_flagged(self):
        rows = [{"incidents": 500, "earliest_record": "2025-11-23", "latest_record": "2026-11-22"}]
        text, numbers = main._period_note("SELECT ...", rows)
        self.assertIn("2025-11-23 to 2026-11-22", text)
        self.assertNotIn("not one year", text)
        self.assertEqual(numbers, {2025.0, 2026.0, 12.0})

    def test_unfiltered_query_without_dates_uses_the_catalog(self):
        text, _ = main._period_note("SELECT COUNT(*) AS n FROM community_crime WHERE geoid = '1'", [{"n": 5}])
        self.assertIn("not one year", text)

    def test_date_filtered_query_without_dates_adds_nothing(self):
        sql = "SELECT COUNT(*) AS n FROM community_crime WHERE \"when\" >= date('2026-11-22', '-12 months')"
        self.assertEqual(main._period_note(sql, [{"n": 5}]), ("", set()))

    def test_query_prompt_defaults_to_twelve_months(self):
        self.assertIn("count only the 12 months up to the last dated record", schema_context(main.DATABASE_PATH))

    def test_note_figures_pass_the_number_check(self):
        rows = [{"area": "A", "incidents": 10, "earliest_record": "2017-04-02", "latest_record": "2026-11-22"}]
        _, numbers = main._period_note("", rows)
        self.assertTrue(main._uses_returned_numbers("A had 10 incidents from 2017 to 2026, about 10 years.", rows, None, numbers))


class Categories(unittest.TestCase):
    def test_prompt_lists_exact_categories_and_forbids_stems(self):
        context = schema_context(main.DATABASE_PATH)
        self.assertIn("bicycle rental", context)
        self.assertIn("category IN", SCHEMA_DESCRIPTION)
        self.assertNotIn("match category with LIKE on its stem", SCHEMA_DESCRIPTION)


class RestoreLead(unittest.TestCase):
    ROWS = [{"area": "South Woodside Park / Woodside Forest / Woodside Park", "listing_count": 0},
            {"area": "Silver Spring (all 19 areas)", "listing_count": 30}]

    def test_dropped_area_sentence_is_restored(self):
        draft = ("Maybe. South Woodside Park / Woodside Forest / Woodside Park has no mapped pharmacy listings for 5,631 residents. "
                 "That gap could mean a thin market.")
        out = main._restore_lead(draft, "Maybe. That gap could mean a thin market.", self.ROWS)
        self.assertEqual(out, "Maybe: South Woodside Park / Woodside Forest / Woodside Park. That gap could mean a thin market.")

    def test_area_already_named_is_left_alone(self):
        kept = "Probably South Woodside Park / Woodside Forest / Woodside Park. It has none."
        self.assertEqual(main._restore_lead("Probably South Woodside Park / Woodside Forest / Woodside Park. It has 9.", kept, self.ROWS), kept)

    def test_no_verdict_no_change(self):
        self.assertEqual(main._restore_lead("South Woodside Park / Woodside Forest / Woodside Park has 7.", "Other.", self.ROWS), "Other.")

    def test_benchmark_is_never_the_lead(self):
        draft = "Maybe. Silver Spring (all 19 areas) has 31 listings."
        self.assertEqual(main._restore_lead(draft, "Maybe. It is unclear.", self.ROWS), "Maybe. It is unclear.")


class VerdictOnlyWhenAsked(unittest.TestCase):
    """A Yes/No/Maybe opening is asked for only when the question asks for a decision."""

    def test_verdict_instructions_depend_on_the_question(self):
        import inspect
        source = inspect.getsource(main._answer_question)
        self.assertIn("only when the question itself asks a yes-or-no question or for a decision", source)
        self.assertIn("answer those directly and do not give a verdict", source)
        self.assertIn("If the question asks for a decision (whether to do something) or where to do it", source)
        self.assertNotIn("Open with a clear verdict (yes, no, or which area) before any figure.\" ", source)



if __name__ == "__main__":
    unittest.main()
