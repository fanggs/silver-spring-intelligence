"""Follow-up questions: earlier questions reach the query step; fresh questions are unchanged."""
import unittest
from unittest.mock import patch

from answers import main

OLD_PROMPT_TAIL = (
    "User question: How many gyms?\n\n"
    "Write the SQLite SELECT query that answers it, plus up to 3 evidence queries when the "
    "guidance above calls for them, each after its own '-- evidence: <label>' line. Output only "
    "the SQL, no explanation and no markdown fences. If the question cannot be "
    "answered from these tables, output exactly: CANNOT_ANSWER"
)

ELLSWORTH_SQL = ("SELECT 'Restaurants' AS label, COUNT(*) AS listing_count, MIN(source_url) AS source_url "
                 "FROM businesses WHERE osm_amenity = 'restaurant' AND geoid IN "
                 "(SELECT geoid FROM places WHERE LOWER(name) = LOWER('Ellsworth'))")


def turn(question, sql=None):
    return main.Turn(question=question, sql=sql)


class Prompt(unittest.TestCase):
    def test_fresh_question_prompt_is_unchanged(self):
        self.assertEqual(main._sql_prompt("SCHEMA\n\n", "How many gyms?"), "SCHEMA\n\n" + OLD_PROMPT_TAIL)
        self.assertEqual(main._sql_prompt("SCHEMA\n\n", "How many gyms?", []), "SCHEMA\n\n" + OLD_PROMPT_TAIL)

    def test_follow_up_prompt_has_earlier_questions_and_sql_after_the_cached_part(self):
        prompt = main._sql_prompt("SCHEMA\n\n", "What about Ellsworth?",
                                  [("How many restaurants are in Fenton Village?", "SELECT 1", "")])
        self.assertTrue(prompt.startswith("SCHEMA\n\n"))
        self.assertIn("1. How many restaurants are in Fenton Village?", prompt)
        self.assertIn("SQL: SELECT 1", prompt)
        self.assertIn("-- question:", prompt)
        self.assertTrue(prompt.endswith("output exactly: CANNOT_ANSWER"))

    def test_only_the_last_three_turns_are_kept_and_trimmed(self):
        q = main.Question(question="x", context=[turn(f"q{i}  with   spaces", "S" * 9000) for i in range(5)])
        turns = main._context_turns(q)
        self.assertEqual([t[0] for t in turns], ["q2 with spaces", "q3 with spaces", "q4 with spaces"])
        self.assertTrue(all(len(t[1]) == 4000 for t in turns))
        self.assertEqual(main._context_turns(main.Question(question="x")), [])
        self.assertEqual(main._context_turns(main.Question(question="x", context=[turn("  ")])), [])


class AnswerLead(unittest.TestCase):
    def test_numbers_are_removed_from_the_earlier_answer(self):
        lead = main._answer_lead("Kilmarock is the strongest choice, with 38.9% below poverty and $47,227 income. More.")
        self.assertEqual(lead, "Kilmarock is the strongest choice, with below poverty and income.")
        self.assertNotRegex(lead, r"\d")

    def test_the_answer_opening_reaches_the_prompt_without_numbers(self):
        q = main.Question(question="who lives there?", context=[turn("Where would a pantry help most?", "SELECT 1")])
        q.context[0].answer = "Kilmarock is the strongest choice, at 38.9%."
        prompt = main._sql_prompt("S\n\n", q.question, main._context_turns(q))
        self.assertIn("Answer began: Kilmarock is the strongest choice, at", prompt)
        self.assertNotIn("38.9", prompt)


class FilteredArea(unittest.TestCase):
    SQL = ("SELECT year, COUNT(*) AS n FROM community_crime WHERE geoid IN "
           "(SELECT geoid FROM places WHERE LOWER(name) = LOWER('Fenton Village')) GROUP BY year")

    def test_unlabelled_rows_get_the_area_from_the_filter(self):
        note = main._filtered_area_note(self.SQL, [{"year": 2024, "n": 3}])
        self.assertIn("limited these rows to Fenton Village", note)
        self.assertNotRegex(note, r"\d")

    def test_labelled_rows_or_no_place_filter_add_nothing(self):
        self.assertEqual(main._filtered_area_note(self.SQL, [{"area": "Fenton Village", "n": 3}]), "")
        self.assertEqual(main._filtered_area_note("SELECT COUNT(*) AS n FROM businesses", [{"n": 3}]), "")


class Restated(unittest.TestCase):
    def test_restated_line_is_split_from_the_sql(self):
        asked, sql = main._split_restated("-- question: How many restaurants are in Ellsworth?\nSELECT 1", "What about Ellsworth?")
        self.assertEqual(asked, "How many restaurants are in Ellsworth?")
        self.assertEqual(sql, "SELECT 1")

    def test_missing_or_unusable_restatement_keeps_the_users_words(self):
        self.assertEqual(main._split_restated("SELECT 1", "What about Ellsworth?"), ("What about Ellsworth?", "SELECT 1"))
        asked, sql = main._split_restated("-- question: " + "x" * 400 + "\nSELECT 1", "What about Ellsworth?")
        self.assertEqual((asked, sql), ("What about Ellsworth?", "SELECT 1"))


class CacheKey(unittest.TestCase):
    def test_fresh_key_unchanged_and_follow_up_key_includes_the_thread(self):
        fresh = main._cache_key(main.Question(question="What about Ellsworth?"))
        self.assertEqual(fresh, main.answer_cache.key(main.DATABASE_PATH, main.MODEL, "What about Ellsworth?"))
        a = main._cache_key(main.Question(question="What about Ellsworth?", context=[turn("How many restaurants are in Fenton Village?")]))
        b = main._cache_key(main.Question(question="What about Ellsworth?", context=[turn("How many gyms are in Fenton Village?")]))
        self.assertNotEqual(a, fresh)
        self.assertNotEqual(a, b)


class EndToEnd(unittest.TestCase):
    def test_follow_up_is_answered_as_the_restated_question(self):
        prompts = []

        def fake(prompt, *args, **kwargs):
            prompts.append(prompt)
            if kwargs.get("stage") == "query_model":
                return "-- question: How many restaurants are in Ellsworth?\n" + ELLSWORTH_SQL
            raise AssertionError("a code-phrased count needs no writing call")

        with patch.object(main, "_ask_claude", side_effect=fake):
            result = main._answer(main.Question(
                question="What about Ellsworth?",
                context=[turn("How many restaurants are in Fenton Village?", "SELECT 2")]))
        self.assertEqual(result["asked"], "How many restaurants are in Ellsworth?")
        self.assertIn("How many restaurants are in Fenton Village?", prompts[0])
        self.assertNotIn("-- question", result["sql"])
        self.assertTrue(result["rows"])

    def test_fresh_question_has_no_asked_field(self):
        with patch.object(main, "_ask_claude", return_value=ELLSWORTH_SQL):
            result = main._answer(main.Question(question="How many restaurants are in Ellsworth?"))
        self.assertNotIn("asked", result)


if __name__ == "__main__":
    unittest.main()
