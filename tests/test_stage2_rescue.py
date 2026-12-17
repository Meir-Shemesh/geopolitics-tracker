import unittest
from types import SimpleNamespace
from unittest import mock

from src.reporting import synthesize as s

HE = "כל המקורות מתארים את חילופי השלטון בישראל ומדגישים היבטים שונים של האירוע, "
BROKEN = HE + "והעיתונאי פארid זכריה טוען שיש הזדמנות אמיתית."
EN = "Every source describes the change of government and stresses a different side of the event in detail."
DE = "Alle Quellen beschreiben den Regierungswechsel und betonen jeweils eine andere Seite des Ereignisses."


def comparison(he=BROKEN):
    return {"topic_label_de": "Regierungswechsel", "comparison_text_he": he, "comparison_text_en": EN,
            "comparison_text_de": DE}


def repair_response(fixes):
    block = SimpleNamespace(type="tool_use", input={"repairs": [{"broken": b, "fixed": f} for b, f in fixes.items()]})
    usage = SimpleNamespace(input_tokens=10, output_tokens=5)
    return SimpleNamespace(content=[block], usage=usage)


class FakeClient:
    def __init__(self, fixes):
        self.calls = 0
        outer = self

        class Messages:
            def create(self, **kwargs):
                outer.calls += 1
                return repair_response(fixes)

        self.messages = Messages()


TOPIC = {"topic_label_en": "Change of government", "article_ids": [1, 2, 3]}
ARTICLES = [{"newspaper": n} for n in ("Die Welt", "Guardian", "USA Today")]
USAGE = {"input_tokens": 1, "output_tokens": 1}


@mock.patch.object(s, "record_api_usage", lambda *a, **k: None)
class RescueTest(unittest.TestCase):
    def run_topic(self, client, articles=ARTICLES, rewrites=None):
        rewrites = rewrites or [comparison(), comparison()]
        with mock.patch.object(s, "write_topic_comparison", side_effect=[(USAGE, c) for c in rewrites]) as write:
            return s.write_topic_comparison_with_retry(client, TOPIC, articles), write.call_count

    def test_only_the_broken_word_is_replaced(self):
        result, writes = self.run_topic(FakeClient({"פארid": "פאריד"}))
        self.assertEqual(result[1]["comparison_text_he"], BROKEN.replace("פארid", "פאריד"))
        self.assertEqual(result[1]["comparison_text_en"], EN)
        self.assertEqual(writes, 2)

    def test_bad_repair_leads_to_one_more_rewrite(self):
        clean = comparison(HE + "והעיתונאי פאריד זכריה טוען שיש הזדמנות אמיתית.")
        result, writes = self.run_topic(FakeClient({"פארid": "פארid"}), rewrites=[comparison(), comparison(), clean])
        self.assertEqual(result[1]["comparison_text_he"], clean["comparison_text_he"])
        self.assertEqual(writes, 3)

    def test_falls_back_only_after_every_step_failed(self):
        result, writes = self.run_topic(FakeClient({}), rewrites=[comparison()] * 3)
        self.assertIsNone(result)
        self.assertEqual(writes, 3)

    def test_one_and_two_article_topics_are_rescued_too(self):
        for n in (1, 2):
            client = FakeClient({"פארid": "פאריד"})
            result, writes = self.run_topic(client, articles=ARTICLES[:n])
            self.assertIsNotNone(result)
            self.assertEqual((client.calls, writes), (1, 2))

    def test_threshold_constant_is_respected(self):
        client = FakeClient({"פארid": "פאריד"})
        with mock.patch.object(s, "MIXED_SCRIPT_RESCUE_MIN_ARTICLES", 3):
            result, writes = self.run_topic(client, articles=ARTICLES[:2])
        self.assertIsNone(result)
        self.assertEqual((client.calls, writes), (0, 2))

    def test_first_answer_is_repaired_when_the_retry_is_worse(self):
        worse = {**comparison(), "comparison_text_en": "placeholder", "comparison_text_de": "placeholder"}
        client = FakeClient({"פארid": "פאריד"})
        result, writes = self.run_topic(client, rewrites=[comparison(), worse])
        self.assertEqual(result[1]["comparison_text_en"], EN)
        self.assertEqual(result[1]["comparison_text_he"], BROKEN.replace("פארid", "פאריד"))
        self.assertEqual((client.calls, writes), (1, 2))

    def test_other_defects_are_not_rescued(self):
        client = FakeClient({"פארid": "פאריד"})
        both = comparison(BROKEN + " </ant")
        result, _ = self.run_topic(client, rewrites=[both, both])
        self.assertIsNone(result)
        self.assertEqual(client.calls, 0)

    def test_exception_inside_the_rescue_means_old_fallback_not_a_crash(self):
        client = FakeClient({"פארid": "פאריד"})
        for boom in (RuntimeError("boom"), KeyError("x"), ValueError("bad")):
            with mock.patch.object(s, "_rescue_mixed_script", side_effect=boom):
                result, writes = self.run_topic(client, rewrites=[comparison(), comparison()])
            self.assertIsNone(result)  # same outcome as before the rescue existed: per-article fallback
            self.assertEqual(writes, 2)

    def test_exception_in_candidate_check_also_falls_back(self):
        with mock.patch.object(s, "_only_mixed_script", side_effect=TypeError("bad data")):
            result, _ = self.run_topic(FakeClient({"פארid": "פאריד"}))
        self.assertIsNone(result)

    def test_api_exception_in_repair_and_rewrite_falls_back(self):
        class Boom:
            class messages:
                @staticmethod
                def create(**kw):
                    raise ConnectionError("down")
        result, writes = self.run_topic(Boom, rewrites=[comparison()] * 3)
        self.assertIsNone(result)

    def test_cost_cap_skips_the_rescue(self):
        client = FakeClient({"פארid": "פאריד"})
        with mock.patch.object(s, "_RESCUE_SPENT_USD", s.MIXED_SCRIPT_RESCUE_MAX_COST_USD):
            result, writes = self.run_topic(client)
        self.assertIsNone(result)
        self.assertEqual((client.calls, writes), (0, 2))

    def test_spend_is_counted_and_cap_trips(self):
        client = FakeClient({"פארid": "פאריד"})
        with mock.patch.object(s, "_RESCUE_SPENT_USD", 0.0):
            self.run_topic(client)
            self.assertGreater(s._RESCUE_SPENT_USD, 0.0)


if __name__ == "__main__":
    unittest.main()
