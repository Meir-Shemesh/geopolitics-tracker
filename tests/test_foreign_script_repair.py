"""Targeted repair of foreign-script characters that survive the retry (synthesize.py) and the ATTENTION line of the daily
wrapper (daily_autorun.py). Mocked API calls only. The damaged word has the shape of the real 24.12 case (section 22785,
"Weidmann" written with Arabic letters inside Hebrew letters)."""

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from scripts import daily_autorun
from src.reporting import synthesize as syn
from src.reporting.text_checks import foreign_script_chars

BAD = "ו\u0627\u06cc\u05d3\u05de\u05df"          # Hebrew vav + Arabic alef/yeh + Hebrew dalet/mem/final nun
STRIPPED = "ודמן"                                 # the same word with only the Arabic letters deleted
HEAD = "במאמר ב-Die Welt סוקרים הכותבים את עשרים וחמש השנים של היורו, ומצטטים את נגיד הבונדסבנק לשעבר ינס "
TAIL = ", המצביעים על פגם מבני ביסוד האיחוד המוניטרי: מדיניות מוניטרית משותפת לצד מדיניות פיסקלית לאומית. " * 2
EN = ("A long enough English comparison text that is not considered suspicious by the output guard. " * 2
      + "Former Bundesbank president Jens Weidmann is quoted. ")
DE = ("Ein ausreichend langer deutscher Vergleichstext, der vom Ausgabe-Schutz nicht als verdächtig gilt. " * 2
      + "Der frühere Bundesbankpräsident Jens Weidmann wird zitiert. ")
DAMAGED_LATIN = "Wei\u0627\u06cc\u062f\u0645\u0627\u0646"  # "Weidmann" with Arabic letters inside, in an English/German text
HEBREW_NAME = "ווידמן"
TOPIC = {"topic_label_en": "Eurozone debt crisis", "topic_label_he": "משבר החוב", "article_ids": [22785]}
ARTICLES = [{"newspaper": "Die Welt", "headline": "Erst Athen, jetzt Paris?", "author": "Jan Dams und Klaus Geiger"}]


def comparison(text_he=HEAD + BAD + TAIL, **over):
    c = {"topic_label_he": TOPIC["topic_label_he"], "topic_label_en": TOPIC["topic_label_en"], "topic_label_de": "Eurokrise",
         "comparison_text_he": text_he, "comparison_text_en": EN, "comparison_text_de": DE}
    c.update(over)
    return c


def client_returning(repairs=None, raises=False):
    usage = SimpleNamespace(input_tokens=700, output_tokens=60, cache_creation_input_tokens=0, cache_read_input_tokens=0)
    response = SimpleNamespace(content=[SimpleNamespace(type="tool_use", input={"repairs": repairs})], usage=usage)
    for r in repairs or []:
        r.setdefault("latin", "Weidmann")  # the separate Latin spelling the v2 tool asks for; None = field missing
        if r["latin"] is None:
            del r["latin"]
    client = mock.Mock()
    client.messages.create.side_effect = RuntimeError("boom") if raises else None
    if not raises:
        client.messages.create.return_value = response
    return client


class Base(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(syn, "record_api_usage")
        patcher.start()
        self.addCleanup(patcher.stop)
        syn._RESCUE_SPENT_USD = 0.0
        syn.STAGE2_EVENT_LOG.clear()
        syn.STAGE2_REJECTED_LOG.clear()


class RepairTest(Base):
    def repair(self, repairs, comp=None, attempt=2):
        return syn.repair_foreign_script(client_returning(repairs), TOPIC, ARTICLES, comp or comparison(), attempt=attempt)

    def test_the_damaged_word_is_replaced_and_nothing_else_changes(self):
        result = self.repair([{"broken": BAD, "fixed": "Weidmann"}])
        self.assertIsNotNone(result)
        _usage, repaired, pairs = result
        self.assertEqual(pairs, [f"{BAD}->Weidmann"])
        self.assertEqual(repaired["comparison_text_he"], HEAD + "Weidmann" + TAIL)
        self.assertFalse(foreign_script_chars(repaired["comparison_text_he"]))
        for key in ("topic_label_he", "topic_label_en", "topic_label_de", "comparison_text_en", "comparison_text_de"):
            self.assertEqual(repaired[key], comparison()[key])

    def test_trailing_punctuation_around_the_damaged_word_survives(self):
        result = self.repair([{"broken": BAD, "fixed": "Weidmann"}], comparison(HEAD + BAD + ", ואחר כך (" + BAD + ")" + TAIL))
        self.assertIsNotNone(result)
        self.assertIn("Weidmann, ואחר כך (Weidmann)", result[1]["comparison_text_he"])

    def test_a_replacement_that_only_deletes_the_foreign_letters_is_refused(self):
        self.assertIsNone(self.repair([{"broken": BAD, "fixed": STRIPPED}]))

    def test_a_replacement_in_a_foreign_script_with_spaces_or_empty_is_refused(self):
        for fixed in ("\u0648\u0627\u06cc\u062f\u0645\u0627\u0646", "Jens Weidmann", "", "x", "W" * 40):
            self.assertIsNone(self.repair([{"broken": BAD, "fixed": fixed}]), fixed)

    def test_a_replacement_fusing_hebrew_and_latin_inside_a_word_is_refused(self):
        self.assertIsNone(self.repair([{"broken": BAD, "fixed": "Wei\u05d3mann"}]))

    def test_an_answer_for_another_word_two_answers_or_none_is_refused(self):
        self.assertIsNone(self.repair([{"broken": "אחר", "fixed": "Weidmann"}]))
        self.assertIsNone(self.repair([{"broken": BAD, "fixed": "Weidmann"}, {"broken": BAD, "fixed": "Asmussen"}]))
        self.assertIsNone(self.repair([]))

    def test_the_same_answer_listed_twice_is_one_repair(self):
        same = {"broken": BAD, "fixed": "Weidmann"}
        self.assertIsNotNone(self.repair([same, dict(same)]))

    def test_an_api_error_gives_none(self):
        self.assertIsNone(syn.repair_foreign_script(client_returning(raises=True), TOPIC, ARTICLES, comparison(), attempt=2))

    def test_too_many_damaged_words_are_not_attempted(self):
        words = ["".join(["a", "\u0627", str(i)]) for i in range(syn.FOREIGN_REPAIR_MAX_ITEMS + 1)]
        client = client_returning([])
        self.assertIsNone(syn.repair_foreign_script(client, TOPIC, ARTICLES, comparison(HEAD + " ".join(words) + TAIL), attempt=2))
        client.messages.create.assert_not_called()

    def test_every_damaged_word_in_every_field_is_fixed_and_the_rest_is_identical(self):
        damaged_de = "Wei\u0627\u06cc\u062f\u0645\u0627\u0646"
        de = DE + " Der Name lautet " + damaged_de + " hier. "
        comp = comparison(HEAD + BAD + TAIL + " " + BAD, comparison_text_de=de)
        result = self.repair([{"broken": BAD, "fixed": "Weidmann"}, {"broken": damaged_de, "fixed": "Weidmann"}], comp)
        self.assertIsNotNone(result)
        self.assertEqual(result[1]["comparison_text_he"], HEAD + "Weidmann" + TAIL + " Weidmann")
        self.assertEqual(result[1]["comparison_text_de"], DE + " Der Name lautet Weidmann hier. ")

    def test_the_word_check_rejects_any_other_change(self):
        original = "אחד שניים " + BAD + " שלושה"
        self.assertTrue(syn._differs_only_in_damaged_words(original, "אחד שניים Weidmann שלושה", set(BAD)))
        self.assertFalse(syn._differs_only_in_damaged_words(original, "אחד שונה Weidmann שלושה", set(BAD)))
        self.assertFalse(syn._differs_only_in_damaged_words(original, "אחד שניים Jens Weidmann שלושה", set(BAD)))


class CrossCheckTest(Base):
    """v2 (a): every Latin-script name must be found in the topic's EN/DE text or in a headline/byline of its articles."""

    def repair(self, repairs, comp=None, attempt=2):
        return syn.repair_foreign_script(client_returning(repairs), TOPIC, ARTICLES, comp or comparison(), attempt=attempt)

    def test_a_latin_name_found_nowhere_is_rejected(self):
        self.assertIsNone(self.repair([{"broken": BAD, "fixed": "Zzyzx", "latin": "Zzyzx"}]))

    def test_a_name_found_only_in_the_metadata_is_accepted_case_insensitively(self):
        self.assertIsNotNone(self.repair([{"broken": BAD, "fixed": "Geiger", "latin": "geiger"}]))   # byline
        self.assertIsNotNone(self.repair([{"broken": BAD, "fixed": "Athen", "latin": "ATHEN"}]))     # headline

    def test_a_name_found_in_the_english_or_german_text_is_accepted(self):
        self.assertIsNotNone(self.repair([{"broken": BAD, "fixed": "WEIDMANN", "latin": "weidmann"}]))
        de_only = comparison(comparison_text_en=EN.replace("Weidmann", "Someone"))
        self.assertIsNotNone(self.repair([{"broken": BAD, "fixed": "Weidmann"}], de_only))

    def test_a_hebrew_fix_still_needs_its_latin_name_to_be_known(self):
        self.assertIsNotNone(self.repair([{"broken": BAD, "fixed": HEBREW_NAME, "latin": "Weidmann"}], attempt=1))
        self.assertIsNone(self.repair([{"broken": BAD, "fixed": HEBREW_NAME, "latin": "Zzyzx"}], attempt=1))
        self.assertIsNone(self.repair([{"broken": BAD, "fixed": HEBREW_NAME, "latin": None}], attempt=1))   # field missing
        self.assertIsNone(self.repair([{"broken": BAD, "fixed": HEBREW_NAME, "latin": ""}], attempt=1))

    def test_a_latin_fix_must_equal_the_separate_latin_field(self):
        self.assertIsNone(self.repair([{"broken": BAD, "fixed": "Weidmann", "latin": "Geiger"}]))

    def test_only_whole_words_count(self):
        self.assertIsNone(self.repair([{"broken": BAD, "fixed": "Weid", "latin": "Weid"}]))


class ScriptByAttemptTest(Base):
    """v2 (b): Hebrew field - attempt 1 Hebrew letters only, attempt 2 Latin; English/German fields - Latin only."""

    def go(self, repairs, comp=None, attempt=2):
        client = client_returning(repairs)
        result = syn.repair_foreign_script(client, TOPIC, ARTICLES, comp or comparison(), attempt=attempt)
        return result, client

    def test_attempt_one_takes_hebrew_letters_and_refuses_latin(self):
        self.assertIsNotNone(self.go([{"broken": BAD, "fixed": HEBREW_NAME}], attempt=1)[0])
        self.assertIsNone(self.go([{"broken": BAD, "fixed": "Weidmann"}], attempt=1)[0])
        self.assertIsNone(self.go([{"broken": BAD, "fixed": "ו-Weidmann"}], attempt=1)[0])

    def test_attempt_two_takes_latin_and_refuses_hebrew(self):
        self.assertIsNotNone(self.go([{"broken": BAD, "fixed": "Weidmann"}], attempt=2)[0])
        self.assertIsNotNone(self.go([{"broken": BAD, "fixed": "ו-Weidmann"}], attempt=2)[0])
        self.assertIsNone(self.go([{"broken": BAD, "fixed": HEBREW_NAME}], attempt=2)[0])

    def test_english_and_german_fields_take_latin_only_in_both_attempts(self):
        comp = comparison(HEAD + "Weidmann" + TAIL, comparison_text_en=EN + " " + DAMAGED_LATIN)
        for attempt in (1, 2):
            self.assertIsNotNone(self.go([{"broken": DAMAGED_LATIN, "fixed": "Weidmann"}], comp, attempt)[0])
            self.assertIsNone(self.go([{"broken": DAMAGED_LATIN, "fixed": HEBREW_NAME}], comp, attempt)[0])
            self.assertIsNone(self.go([{"broken": DAMAGED_LATIN, "fixed": "ו-Weidmann"}], comp, attempt)[0])

    def test_the_same_damaged_word_in_a_hebrew_and_an_english_field_is_not_attempted(self):
        comp = comparison(HEAD + DAMAGED_LATIN + TAIL, comparison_text_en=EN + " " + DAMAGED_LATIN)
        result, client = self.go([{"broken": DAMAGED_LATIN, "fixed": "Weidmann"}], comp)
        self.assertIsNone(result)
        client.messages.create.assert_not_called()

    def test_the_prompt_asks_for_the_script_of_the_attempt(self):
        for attempt, wanted in ((1, "HEBREW LETTERS ONLY"), (2, "LATIN LETTERS")):
            _result, client = self.go([{"broken": BAD, "fixed": "Weidmann"}], attempt=attempt)
            prompt = client.messages.create.call_args.kwargs["messages"][0]["content"]
            self.assertIn(wanted, prompt)
            self.assertIn("`latin`", prompt)


class FlowTest(Base):
    def run_flow(self, client, comps):
        """write_topic_comparison_with_retry with the writer answering with each of comps in turn."""
        answers = iter(comps)
        calls = []

        def fake(c, topic, arts, feedback=None):
            calls.append(feedback)
            return {"input_tokens": 1}, next(answers)

        with mock.patch.object(syn, "write_topic_comparison", side_effect=fake):
            result = syn.write_topic_comparison_with_retry(client, TOPIC, ARTICLES)
        return result, calls

    def outcomes(self):
        return [(e["kind"], e["outcome"]) for e in syn.STAGE2_EVENT_LOG]

    def test_after_a_failed_retry_the_damaged_word_is_repaired_instead_of_falling_back(self):
        client = client_returning([{"broken": BAD, "fixed": "Weidmann"}])
        result, calls = self.run_flow(client, [comparison(), comparison()])
        self.assertIsNotNone(result)
        self.assertEqual(len(calls), 2)  # the original answer and the one retry, nothing more
        self.assertIn("Weidmann", result[1]["comparison_text_he"])
        self.assertFalse(foreign_script_chars(result[1]["comparison_text_he"]))
        self.assertEqual(self.outcomes(), [("foreign_script_chars", "resolved_by_foreign_repair")])

    def test_a_hebrew_answer_at_attempt_one_is_taken_with_one_call_and_documented(self):
        client = client_returning([{"broken": BAD, "fixed": HEBREW_NAME}])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            result, _calls = self.run_flow(client, [comparison(), comparison()])
        self.assertIsNotNone(result)
        self.assertEqual(client.messages.create.call_count, 1)
        self.assertIn(HEBREW_NAME, result[1]["comparison_text_he"])
        (event,) = syn.STAGE2_EVENT_LOG
        self.assertEqual(event["outcome"], "resolved_by_foreign_repair")
        self.assertIn(f"repaired: {BAD}->{HEBREW_NAME}", event["detail"])
        self.assertEqual(out.getvalue().count("INFO: foreign-script word(s) repaired"), 1)
        self.assertNotIn("ATTENTION", out.getvalue())

    def test_a_retry_that_cleans_the_text_makes_no_repair_call(self):
        client = client_returning([{"broken": BAD, "fixed": "Weidmann"}])
        result, _calls = self.run_flow(client, [comparison(), comparison(HEAD + "Weidmann" + TAIL)])
        self.assertIsNotNone(result)
        client.messages.create.assert_not_called()
        self.assertEqual(self.outcomes(), [("foreign_script_chars", "resolved_by_retry")])

    def test_a_failed_repair_falls_back_as_before_and_is_recorded_as_failed(self):
        client = client_returning([{"broken": BAD, "fixed": STRIPPED}])
        result, _calls = self.run_flow(client, [comparison(), comparison()])
        self.assertIsNone(result)
        self.assertEqual(client.messages.create.call_count, 2)  # two tries
        outcomes = self.outcomes()
        self.assertIn(("foreign_repair", "foreign_repair_failed"), outcomes)
        self.assertEqual(outcomes.count(("foreign_script_chars", "fell_to_fallback")), 2)

    def test_the_cost_cap_stops_the_repair_and_is_recorded(self):
        syn._RESCUE_SPENT_USD = syn.MIXED_SCRIPT_RESCUE_MAX_COST_USD
        client = client_returning([{"broken": BAD, "fixed": "Weidmann"}])
        result, _calls = self.run_flow(client, [comparison(), comparison()])
        self.assertIsNone(result)
        client.messages.create.assert_not_called()
        self.assertIn(("foreign_repair", "foreign_repair_failed"), self.outcomes())

    def test_a_text_with_another_defect_too_is_not_attempted_and_not_recorded_as_failed(self):
        both = comparison(HEAD + BAD + TAIL + " נתניהu")  # foreign letters AND a fused Hebrew/Latin word
        client = client_returning([{"broken": BAD, "fixed": "Weidmann"}])
        with mock.patch.object(syn, "_safe_rescue", return_value=None):
            result, _calls = self.run_flow(client, [both, both])
        self.assertIsNone(result)
        client.messages.create.assert_not_called()
        self.assertNotIn(("foreign_repair", "foreign_repair_failed"), self.outcomes())

    def test_an_api_error_in_the_repair_never_raises_out_of_the_writer(self):
        result, _calls = self.run_flow(client_returning(raises=True), [comparison(), comparison()])
        self.assertIsNone(result)
        self.assertIn(("foreign_repair", "foreign_repair_failed"), self.outcomes())


class AttentionNotesTest(unittest.TestCase):
    def notes(self, events):
        with tempfile.TemporaryDirectory() as tmp:
            flags = Path(tmp) / "data" / "processed" / "review_flags"
            flags.mkdir(parents=True)
            if events is not None:
                (flags / "2026-12-24.stage2_events.json").write_text(
                    json.dumps({"report_date": "2026-12-24", "events": events}), encoding="utf-8")
            with mock.patch.object(daily_autorun, "PROJECT_ROOT", Path(tmp)):
                return daily_autorun.foreign_repair_attention_notes("2026-12-24")

    def test_only_failed_repairs_become_attention(self):
        events = [{"topic": "A", "article_ids": [1], "kind": "foreign_repair", "detail": "no trustworthy fix after two tries",
                   "outcome": "foreign_repair_failed"},
                  {"topic": "B", "article_ids": [2], "kind": "foreign_script_chars", "outcome": "resolved_by_foreign_repair"},
                  {"topic": "C", "article_ids": [3], "kind": "foreign_script_chars", "outcome": "fell_to_fallback"}]
        notes = self.notes(events)
        self.assertEqual(len(notes), 1)
        self.assertIn("'A'", notes[0])

    def test_no_file_or_no_failure_means_no_attention(self):
        self.assertEqual(self.notes(None), [])
        self.assertEqual(self.notes([]), [])


class InfoNotesTest(unittest.TestCase):
    def notes(self, events, raw=None):
        with tempfile.TemporaryDirectory() as tmp:
            flags = Path(tmp) / "data" / "processed" / "review_flags"
            flags.mkdir(parents=True)
            if raw is not None:
                (flags / "2026-12-24.stage2_events.json").write_text(raw, encoding="utf-8")
            elif events is not None:
                (flags / "2026-12-24.stage2_events.json").write_text(
                    json.dumps({"report_date": "2026-12-24", "events": events}), encoding="utf-8")
            with mock.patch.object(daily_autorun, "PROJECT_ROOT", Path(tmp)):
                return daily_autorun.foreign_repair_info_notes("2026-12-24")

    def test_one_info_line_per_repaired_topic_with_the_pairs(self):
        events = [{"topic": "A", "article_ids": [1], "kind": "foreign_script_chars", "outcome": "resolved_by_foreign_repair",
                   "detail": "langs=he | repaired: X->Weidmann; Y->Trump"},
                  {"topic": "A", "article_ids": [1], "kind": "foreign_script_chars", "outcome": "resolved_by_foreign_repair",
                   "detail": "again"},
                  {"topic": "B", "article_ids": [2], "kind": "foreign_script_chars", "outcome": "resolved_by_retry", "detail": ""},
                  {"topic": "C", "article_ids": [3], "kind": "foreign_repair", "outcome": "foreign_repair_failed", "detail": "x"}]
        notes = self.notes(events)
        self.assertEqual(len(notes), 1)
        self.assertIn("'A'", notes[0])
        self.assertIn("X->Weidmann; Y->Trump", notes[0])

    def test_no_file_or_nothing_repaired_means_no_info(self):
        self.assertEqual(self.notes(None), [])
        self.assertEqual(self.notes([]), [])

    def test_corrupt_json_returns_empty_list(self):
        self.assertEqual(self.notes(None, raw="{not json"), [])

    def test_missing_field_returns_empty_list(self):
        self.assertEqual(self.notes(None, raw=json.dumps({"report_date": "2026-12-24"})), [])
        self.assertEqual(self.notes(None, raw=json.dumps({"events": [None, 5]})), [])


if __name__ == "__main__":
    unittest.main()
