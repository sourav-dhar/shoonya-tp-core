"""P5-1b: which licence an export may carry and how far it may be published (``hub.licenses``; design spec D.7 and
the owner's decision D4). Informative rules, not legal advice.
"""

from django.test import SimpleTestCase

from hub import licenses

ALL = ["cc-by-4.0", "cc-by-sa-4.0", "cc-by-nc-4.0", "cc-by-nc-sa-4.0"]
NC = ["cc-by-nc-4.0", "cc-by-nc-sa-4.0"]
EVERYWHERE = ["private", "gated", "public"]


def of(*web, own_rows=0, community_texts=False, written_rows=0):
    return licenses.terms(web, own_rows, community_texts, written_rows)


class CompatibilityTests(SimpleTestCase):
    def test_each_row_of_the_table(self):
        cases = {
            "cc0-1.0": ALL,
            "mit": ALL,
            "apache-2.0": ALL,
            "cc-by-4.0": ALL,
            "odc-by": ALL,
            "cc-by-sa-4.0": ["cc-by-sa-4.0"],
            "cc-by-sa-3.0": ["cc-by-sa-4.0"],
            "cc-by-nc-4.0": NC,
            "cc-by-nc-2.0": NC,
            "cc-by-nc-sa-4.0": ["cc-by-nc-sa-4.0"],
        }
        for source, choices in cases.items():
            with self.subTest(source=source):
                terms = of(source)
                self.assertEqual(terms["choices"], choices)
                self.assertEqual(terms["default"], choices[0])
                self.assertEqual(terms["visibility"], EVERYWHERE)

    def test_the_owners_labels_on_web_text_default_to_cc_by(self):
        self.assertEqual(of("odc-by")["default"], "cc-by-4.0")

    def test_no_unknown_or_no_derivatives_licence_is_published(self):
        for source in (None, "", "unknown", "other", "cc-by-nd-4.0", "cc-by-nc-nd-4.0", "odbl", "gpl-3.0", "llama3"):
            with self.subTest(source=source):
                terms = of(source)
                self.assertEqual(terms["choices"], [])
                self.assertIsNone(terms["default"])
                self.assertEqual(terms["visibility"], ["private"])
                self.assertTrue(terms["reasons"])

    def test_one_unknown_source_keeps_the_whole_export_private(self):
        self.assertEqual(of("odc-by", None)["visibility"], ["private"])

    def test_several_licences_of_one_source_all_apply(self):
        self.assertEqual(of("cc-by-4.0, cc-by-nc-4.0")["choices"], NC)
        self.assertEqual(of("cc-by-4.0, other")["choices"], [])

    def test_the_id_is_read_whatever_its_case(self):
        self.assertEqual(of(" CC-BY-4.0 ")["choices"], ALL)

    def test_sources_whose_licences_do_not_fit_together_stay_private(self):
        terms = of("cc-by-sa-4.0", "cc-by-nc-4.0")
        self.assertEqual((terms["choices"], terms["visibility"]), ([], ["private"]))
        self.assertTrue(any("together" in reason for reason in terms["reasons"]))

    def test_texts_that_are_not_from_hugging_face_need_the_owners_word(self):
        terms = of(own_rows=3)
        self.assertEqual((terms["choices"], terms["visibility"]), ([], ["private"]))
        self.assertTrue(any("community" in reason for reason in terms["reasons"]))

    def test_community_texts_go_out_gated_and_non_commercial_only(self):
        terms = of(own_rows=3, community_texts=True)
        self.assertEqual(terms["choices"], ["cc-by-nc-4.0"])
        self.assertEqual(terms["visibility"], ["private", "gated"])

    def test_written_answers_are_community_texts(self):
        terms = of("odc-by", written_rows=1)
        self.assertEqual(terms["choices"], ["cc-by-nc-4.0"])
        self.assertEqual(terms["visibility"], ["private", "gated"])

    def test_written_answers_on_a_share_alike_source_stay_private(self):
        self.assertEqual(of("cc-by-sa-4.0", written_rows=1)["visibility"], ["private"])

    def test_the_licence_never_covers_the_source_text(self):
        self.assertIn("source", of("odc-by")["covers"])
        self.assertIn("keeps its own terms", of("odc-by")["covers"])


class CheckTests(SimpleTestCase):
    def test_private_needs_no_licence_when_none_may_be_given(self):
        self.assertEqual(licenses.check(of(None), None, "private"), (True, []))

    def test_an_unknown_source_is_refused_beyond_private(self):
        for visibility in ("gated", "public"):
            ok, reasons = licenses.check(of(None), "cc-by-4.0", visibility)
            self.assertFalse(ok)
            self.assertTrue(reasons)

    def test_a_licence_that_is_not_a_choice_is_refused(self):
        for chosen in ("cc-by-4.0", "mit", "no-such-thing"):
            ok, reasons = licenses.check(of("cc-by-nc-4.0"), chosen, "private")
            self.assertFalse(ok, chosen)
            self.assertTrue(reasons)

    def test_publishing_needs_a_licence(self):
        self.assertFalse(licenses.check(of("odc-by"), None, "public")[0])
        self.assertTrue(licenses.check(of("odc-by"), "cc-by-4.0", "public")[0])

    def test_community_texts_are_never_public(self):
        terms = of(own_rows=1, community_texts=True)
        self.assertTrue(licenses.check(terms, "cc-by-nc-4.0", "gated")[0])
        self.assertFalse(licenses.check(terms, "cc-by-nc-4.0", "public")[0])

    def test_an_unknown_visibility_is_refused(self):
        self.assertFalse(licenses.check(of("odc-by"), "cc-by-4.0", "everyone")[0])
