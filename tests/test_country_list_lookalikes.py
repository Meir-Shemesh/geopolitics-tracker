"""Country list completeness and the lookalike-code bug (Zambia tagged ZA, Uganda UA, Lithuania LY). Pure text, no DB."""
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.common.country_aliases import named_countries  # noqa: E402
from src.common.geo_taxonomy import COUNTRY_LIST, COUNTRY_TO_REGION, REGION_LABELS  # noqa: E402

MAP_IDS = {m.upper() for m in re.findall(r'id="([a-z]{2})"', (ROOT / "src/publishing/assets/map/world.svg").read_text(encoding="utf-8"))}


class CountryListTest(unittest.TestCase):
    def test_every_country_is_on_the_map_has_a_region_and_three_names(self):
        for code, info in COUNTRY_LIST.items():
            self.assertIn(code, MAP_IDS, code)
            self.assertIn(COUNTRY_TO_REGION.get(code), REGION_LABELS, code)
            for key in ("name_en", "name_he", "name_de"):
                self.assertTrue(info.get(key), (code, key))
        self.assertEqual(set(COUNTRY_TO_REGION), set(COUNTRY_LIST))

    def test_the_countries_found_mistagged_in_the_archive_are_in_the_list(self):
        for code in ("ZM", "UG", "LT", "EE", "LV", "PY", "HT", "EC", "SG", "RW", "ZW", "MM", "ID", "PH", "GL"):
            self.assertIn(code, COUNTRY_LIST, code)

    def test_the_analysis_prompt_forbids_lookalike_codes(self):
        text = (ROOT / "src/analysis/analyze.py").read_text(encoding="utf-8")
        self.assertIn("never use the code of a different country whose code or name looks similar", text)

    def test_the_lookalike_examples_in_the_prompt_are_countries_missing_from_the_list(self):
        # an example naming a country that IS in the list would contradict the list the same prompt carries
        text = (ROOT / "src/analysis/analyze.py").read_text(encoding="utf-8")
        for example, own_code, lookalike in (("Niger", "NE", "NG"), ("Slovenia", "SI", "SK"), ("Mauritania", "MR", "MU")):
            self.assertIn(f"{example} is not {lookalike}", text)
            self.assertNotIn(own_code, COUNTRY_LIST)
            self.assertIn(lookalike, COUNTRY_LIST)


class LookalikeAliasTest(unittest.TestCase):
    def test_each_country_is_named_by_its_own_code(self):
        self.assertEqual(named_countries("Aid cuts and HIV deaths in Zambia"), {"ZM"})
        self.assertEqual(named_countries("What will happen to Uganda when Museveni goes?"), {"UG"})
        self.assertEqual(named_countries("NATO jets shoot down drone in Lithuanian airspace"), {"LT"})
        self.assertEqual(named_countries("Bankenkrise in Paraguay"), {"PY"})
        self.assertEqual(named_countries("Estonia's spy chief"), {"EE"})

    def test_compound_names_do_not_leak_into_the_shorter_country(self):
        self.assertNotIn("GN", named_countries("Papua New Guinea and Equatorial Guinea and Guinea-Bissau"))
        self.assertIn("GN", named_countries("The junta in Guinea"))
        self.assertNotIn("CG", named_countries("the Democratic Republic of the Congo"))
        self.assertNotIn("CG", named_countries("die Demokratische Republik Kongo"))
        self.assertIn("CG", named_countries("Congo-Brazzaville"))

    def test_regions_of_new_countries_match_comparable_existing_ones(self):
        from src.common.geo_taxonomy import COUNTRY_TO_REGION as R
        self.assertEqual(R["NP"], R["IN"])      # South Asia is far_east here
        self.assertEqual(R["HT"], R["CU"])      # the Caribbean is south_america here
        self.assertEqual(R["GL"], R["CA"])      # geography, as the map region chips do; Denmark stays europe
        self.assertEqual(R["DK"], "europe")


if __name__ == "__main__":
    unittest.main()
