"""Targeted repair of a Hebrew-letter newspaper name that survives the rewrite (synthesize.py), and the ATTENTION line of
the daily email (daily_autorun.py). Mocked API calls only; the leaked sentence is the real one from section 9941 (2026-12-19)."""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from scripts import daily_autorun
from src.reporting import synthesize as syn
from src.reporting.text_checks import hebrew_newspaper_name_tells

LEAK = "בפרנקפורטר אלגמיינה צייטונג"
FIXED = "ב-Frankfurter Allgemeine Zeitung"
HEAD = "סביב ועידת ה-G20 במיאמי מתגלה פער בולט בין ההתמקדות הגרמנית לבין הזווית האמריקנית הרחבה יותר. "
TAIL = " מופיעות ארבע כתבות שונות שמהללות את מרץ, ובטור ב-Washington Post פריד זכריה מתמקד במגמה רחבה יותר של העולם. " * 2
EN = "A long enough English comparison text that is not considered suspicious by the output guard. " * 2
DE = "Ein ausreichend langer deutscher Vergleichstext, der vom Ausgabe-Schutz nicht als verdächtig gilt. " * 2
TOPIC = {"topic_label_en": "G-20 Miami summit", "topic_label_he": "ועידת ה-G20 במיאמי", "article_ids": [1, 2]}
ARTICLES = [{"newspaper": "Frankfurter Allgemeine Zeitung"}, {"newspaper": "Washington Post"}]


def comparison(text_he=HEAD + LEAK + TAIL):
    return {"topic_label_he": TOPIC["topic_label_he"], "topic_label_en": "G-20 Miami summit", "topic_label_de": "G-20-Gipfel",
            "comparison_text_he": text_he, "comparison_text_en": EN, "comparison_text_de": DE}


def client_returning(repairs=None, raises=False):
    usage = SimpleNamespace(input_tokens=700, output_tokens=60, cache_creation_input_tokens=0, cache_read_input_tokens=0)
    response = SimpleNamespace(content=[SimpleNamespace(type="tool_use", input={"repairs": repairs})], usage=usage)
    client = mock.Mock()
    client.messages.create.side_effect = RuntimeError("boom") if raises else None
    if not raises:
        client.messages.create.return_value = response
    return client


class RepairTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(syn, "record_api_usage")
        patcher.start()
        self.addCleanup(patcher.stop)
        syn._RESCUE_SPENT_USD = 0.0

    def repair(self, repairs, comp=None):
        return syn.repair_hebrew_newspaper_names(client_returning(repairs), TOPIC, ARTICLES, comp or comparison())

    def test_the_real_9941_phrase_is_repaired_and_nothing_else_changes(self):
        result = self.repair([{"broken": LEAK, "fixed": FIXED}])
        self.assertIsNotNone(result)
        _usage, repaired = result
        self.assertEqual(repaired["comparison_text_he"], HEAD + FIXED + TAIL)
        self.assertFalse(hebrew_newspaper_name_tells(repaired["comparison_text_he"]))
        for key in ("topic_label_he", "topic_label_en", "topic_label_de", "comparison_text_en", "comparison_text_de"):
            self.assertEqual(repaired[key], comparison()[key])

    def test_a_name_that_is_not_one_of_the_topics_newspapers_is_refused(self):
        self.assertIsNone(self.repair([{"broken": LEAK, "fixed": "ב-Süddeutsche Zeitung"}]))

    def test_a_replacement_in_hebrew_letters_or_free_text_is_refused(self):
        self.assertIsNone(self.repair([{"broken": LEAK, "fixed": "ב-פרנקפורטר"}]))
        self.assertIsNone(self.repair([{"broken": LEAK, "fixed": "ב-Frankfurter Allgemeine Zeitung ומשהו נוסף"}]))

    def test_a_repair_that_leaves_another_leak_is_refused(self):
        comp = comparison(HEAD + LEAK + TAIL + " וגם גארדיין כותב.")
        self.assertIsNone(self.repair([{"broken": LEAK, "fixed": FIXED}], comp))

    def test_a_fragment_not_in_the_text_or_without_a_tell_is_refused(self):
        self.assertIsNone(self.repair([{"broken": "בפרנקפורטר אלגמיינה", "fixed": FIXED}, {"broken": "לא קיים", "fixed": FIXED}]))
        self.assertIsNone(self.repair([{"broken": "ועידת", "fixed": FIXED}]))

    def test_an_empty_answer_or_an_api_error_gives_none(self):
        self.assertIsNone(self.repair([]))
        self.assertIsNone(syn.repair_hebrew_newspaper_names(client_returning(raises=True), TOPIC, ARTICLES, comparison()))

    def test_the_same_phrase_listed_three_times_is_one_repair(self):
        # live test on 9941: the model returned the identical repair once per tell (three times)
        same = {"broken": LEAK, "fixed": FIXED}
        result = self.repair([same, dict(same), dict(same)])
        self.assertIsNotNone(result)
        self.assertEqual(result[1]["comparison_text_he"], HEAD + FIXED + TAIL)

    def test_duplicates_do_not_count_toward_the_item_limit(self):
        same = {"broken": LEAK, "fixed": FIXED}
        self.assertIsNotNone(self.repair([same] * (syn.HEBREW_NAME_REPAIR_MAX_ITEMS + 3)))

    def test_two_different_replacements_for_one_phrase_are_refused(self):
        self.assertIsNone(self.repair([{"broken": LEAK, "fixed": FIXED},
                                       {"broken": LEAK, "fixed": "ב-Washington Post"}]))

    def test_the_label_is_repaired_too(self):
        comp = comparison()
        comp["topic_label_he"] = "גארדיין ו" + "ועידת ה-G20"
        arts = ARTICLES + [{"newspaper": "Guardian"}]
        r = syn.repair_hebrew_newspaper_names(client_returning(
            [{"broken": "גארדיין", "fixed": "The Guardian"}, {"broken": LEAK, "fixed": FIXED}]), TOPIC, arts, comp)
        self.assertIsNotNone(r)
        self.assertNotIn("גארדיין", r[1]["topic_label_he"])


class LeftoverFlowTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(syn, "record_api_usage")
        patcher.start()
        self.addCleanup(patcher.stop)
        syn._RESCUE_SPENT_USD = 0.0

    def run_retry(self, client, rewrite_text):
        calls = []

        def fake(c, topic, arts, feedback=None):
            calls.append(feedback)
            return {"input_tokens": 1}, comparison(rewrite_text)

        with mock.patch.object(syn, "write_topic_comparison", side_effect=fake):
            result = syn._retry_for_hebrew_newspaper_names(client, TOPIC, ARTICLES, {"input_tokens": 0}, comparison())
        return result, calls

    def test_rewrite_fails_then_the_targeted_repair_fixes_it(self):
        (_u, comp), calls = self.run_retry(client_returning([{"broken": LEAK, "fixed": FIXED}]), HEAD + LEAK + TAIL)
        self.assertEqual(len(calls), 1)  # still exactly one full rewrite
        self.assertEqual(comp["comparison_text_he"], HEAD + FIXED + TAIL)

    def test_when_the_repair_fails_the_text_is_published_as_before_and_the_audit_flags_it(self):
        (_u, comp), calls = self.run_retry(client_returning(raises=True), HEAD + LEAK + TAIL)
        self.assertEqual(comp["comparison_text_he"], HEAD + LEAK + TAIL)
        sec = dict(comp, category="diplomacy_international", article_ids=[])
        flags = syn.audit_sections([sec], [])
        self.assertTrue(any(f.startswith("NEWSPAPER NAME IN HEBREW LETTERS") for f in flags), flags)

    def test_a_clean_rewrite_makes_no_repair_call(self):
        client = client_returning([{"broken": LEAK, "fixed": FIXED}])
        (_u, comp), _calls = self.run_retry(client, HEAD + FIXED + TAIL)
        client.messages.create.assert_not_called()
        self.assertEqual(comp["comparison_text_he"], HEAD + FIXED + TAIL)

    def test_the_cost_cap_stops_the_repair(self):
        syn._RESCUE_SPENT_USD = syn.MIXED_SCRIPT_RESCUE_MAX_COST_USD
        client = client_returning([{"broken": LEAK, "fixed": FIXED}])
        (_u, comp), _calls = self.run_retry(client, HEAD + LEAK + TAIL)
        client.messages.create.assert_not_called()
        self.assertEqual(comp["comparison_text_he"], HEAD + LEAK + TAIL)

    def test_the_repair_never_raises_out_of_the_writer(self):
        client = mock.Mock()
        client.messages.create.side_effect = KeyboardInterrupt  # not an Exception subclass: must not be swallowed silently
        with self.assertRaises(KeyboardInterrupt):
            self.run_retry(client, HEAD + LEAK + TAIL)


class AttentionNotesTest(unittest.TestCase):
    def notes(self, content):
        with tempfile.TemporaryDirectory() as tmp:
            flags = Path(tmp) / "data" / "processed" / "review_flags"
            flags.mkdir(parents=True)
            if content is not None:
                (flags / "2026-12-19.txt").write_text(content, encoding="utf-8")
            with mock.patch.object(daily_autorun, "PROJECT_ROOT", Path(tmp)):
                return daily_autorun.name_leak_attention_notes("2026-12-19")

    def test_only_name_leak_lines_become_attention(self):
        text = ("NEWSPAPER NAME IN HEBREW LETTERS in comparison_text_he of 'X': צייטונג (= Süddeutsche Zeitung)\n"
                "NEWSPAPER COUNT: comparison_text_en of 'Y' says 4 newspapers, but its articles come from 3\n")
        notes = self.notes(text)
        self.assertEqual(len(notes), 1)
        self.assertTrue(notes[0].startswith("NEWSPAPER NAME IN HEBREW LETTERS"))

    def test_no_file_or_no_leak_means_no_attention(self):
        self.assertEqual(self.notes(None), [])
        self.assertEqual(self.notes("NEWSPAPER COUNT: something\n"), [])


if __name__ == "__main__":
    unittest.main()
