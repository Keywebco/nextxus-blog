"""Offline tests for the cut-off check and the checker-disagreement repair.
No network: the checkers and the writer are replaced by fakes."""
import os, sys, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import writer  # noqa: E402

PASS = "VERDICT: PASS\nUNSUPPORTED:\n- none"
FAIL_ITEMS = "VERDICT: FAIL\nUNSUPPORTED:\n- The roots of the clash lay in the aftermath of the English civil war."
FAIL_NONE = "VERDICT: FAIL\nUNSUPPORTED:\n- none"


class CutOff(unittest.TestCase):
    def test_heading_then_complete_paragraph_single_newline(self):
        self.assertTrue(writer.ends_cleanly("## A closing note on the sector pages\nThe sector pages describe the design."))

    def test_heading_then_complete_paragraph_blank_line(self):
        self.assertTrue(writer.ends_cleanly("Text.\n\n## Heading\n\nLast paragraph ends well."))

    def test_bare_heading_rejected(self):
        self.assertFalse(writer.ends_cleanly("Text.\n\n## Bare heading"))
        self.assertFalse(writer.ends_cleanly("## Only a heading"))

    def test_cut_off_text_rejected(self):
        self.assertFalse(writer.ends_cleanly("The line recasts"))
        self.assertFalse(writer.ends_cleanly("Text.\n\n## Heading\nCut off mid"))

    def test_empty_rejected(self):
        self.assertFalse(writer.ends_cleanly(""))

    def test_quoted_ending_ok(self):
        self.assertTrue(writer.ends_cleanly('He said "stop."'))

    def test_heading_and_paragraph_render_separately(self):
        html = writer.body_to_html("## Head\nText under it.")
        self.assertIn("<h2>Head</h2>", html)
        self.assertIn("<p>Text under it.</p>", html)


class Disagreement(unittest.TestCase):
    def setUp(self):
        self.topic = {"source_text": "x " * 400, "kind": "library", "id": "t", "label": "L"}
        self.calls = []

    def fake_checkers(self, answers):
        def f(prov, system, user):
            self.calls.append(prov)
            a = answers[prov]
            if isinstance(a, Exception):
                raise a
            return a, f"gatekeeper:{prov}"
        writer.checker_call_one = f

    def test_one_pass_one_fail_is_disagreement(self):
        self.fake_checkers({"deepseek": PASS, "gemini": FAIL_ITEMS})
        ok, _, _ = writer.claim_check(self.topic, "t", "s", "b", "gatekeeper:mimo", need_two_answers=True)
        self.assertFalse(ok)
        self.assertTrue(writer.claim_check.last_detail["disagreement"])
        self.assertEqual(self.calls, ["deepseek", "gemini"])

    def test_fail_first_then_pass_is_disagreement(self):
        self.fake_checkers({"deepseek": FAIL_ITEMS, "gemini": PASS})
        ok, _, _ = writer.claim_check(self.topic, "t", "s", "b", "gatekeeper:mimo", need_two_answers=True)
        self.assertFalse(ok)
        self.assertTrue(writer.claim_check.last_detail["disagreement"])

    def test_two_fails_not_disagreement(self):
        self.fake_checkers({"deepseek": FAIL_ITEMS, "gemini": FAIL_ITEMS})
        ok, _, _ = writer.claim_check(self.topic, "t", "s", "b", "gatekeeper:mimo", need_two_answers=True)
        self.assertFalse(ok)
        self.assertFalse(writer.claim_check.last_detail["disagreement"])

    def test_fail_without_listed_items_not_disagreement(self):
        self.fake_checkers({"deepseek": PASS, "gemini": FAIL_NONE})
        writer.claim_check(self.topic, "t", "s", "b", "gatekeeper:mimo", need_two_answers=True)
        self.assertFalse(writer.claim_check.last_detail["disagreement"])

    def test_fail_plus_unavailable_not_disagreement_and_closed(self):
        self.fake_checkers({"deepseek": FAIL_ITEMS, "gemini": RuntimeError("429"), "deepai": RuntimeError("503")})
        ok, _, _ = writer.claim_check(self.topic, "t", "s", "b", "gatekeeper:mimo", need_two_answers=True)
        self.assertFalse(ok)
        self.assertFalse(writer.claim_check.last_detail["disagreement"])

    def test_deepai_stands_in_when_gemini_unavailable(self):
        self.fake_checkers({"deepseek": PASS, "gemini": RuntimeError("429"), "deepai": PASS})
        ok, models, _ = writer.claim_check(self.topic, "t", "s", "b", "gatekeeper:mimo", need_two_answers=True)
        self.assertTrue(ok)
        self.assertEqual(models, "gatekeeper:deepseek+gatekeeper:deepai")

    def test_two_passes(self):
        self.fake_checkers({"deepseek": PASS, "gemini": PASS})
        ok, _, _ = writer.claim_check(self.topic, "t", "s", "b", "gatekeeper:mimo", need_two_answers=True)
        self.assertTrue(ok)

    def test_writer_provider_never_checks(self):
        self.fake_checkers({"gemini": PASS, "deepai": PASS})
        ok, _, _ = writer.claim_check(self.topic, "t", "s", "b", "gatekeeper:deepseek", need_two_answers=True)
        self.assertTrue(ok)
        self.assertNotIn("deepseek", self.calls)

    def test_default_stops_at_first_fail(self):
        self.fake_checkers({"deepseek": FAIL_ITEMS, "gemini": PASS})
        ok, _, _ = writer.claim_check(self.topic, "t", "s", "b", "gatekeeper:mimo")
        self.assertFalse(ok)
        self.assertEqual(self.calls, ["deepseek"])

    def test_flagged_items_extracted(self):
        self.fake_checkers({"deepseek": PASS, "gemini": FAIL_ITEMS})
        writer.claim_check(self.topic, "t", "s", "b", "gatekeeper:mimo", need_two_answers=True)
        self.assertEqual(writer.flagged_claims(writer.claim_check.last_detail),
                         ["The roots of the clash lay in the aftermath of the English civil war."])


if __name__ == "__main__":
    unittest.main(verbosity=2)
