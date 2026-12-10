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


class Moralizing(unittest.TestCase):
    SRC = "Cromwell won at Dunbar. The prisoners suffered terribly."

    def test_flags_phrases_not_in_source(self):
        txt = "Cromwell won. It is easy to read the night as luck. This is a plain lesson. It reminds us of risk."
        got = writer.moralizing_phrases(txt, self.SRC)
        self.assertTrue(any("easy to read" in g for g in got))
        self.assertTrue(any("plain lesson" in g for g in got))
        self.assertTrue(any("reminds us" in g for g in got))

    def test_allows_phrase_the_source_uses(self):
        src = "Historians call it proof that preparation works. A plain lesson, they said."
        self.assertEqual(writer.moralizing_phrases("Some call it a plain lesson.", src), [])

    def test_clean_text_passes(self):
        self.assertEqual(writer.moralizing_phrases("Cromwell won at Dunbar. Prisoners suffered.", self.SRC), [])

    def test_teaches_us_and_stands_as(self):
        self.assertTrue(writer.moralizing_phrases("The battle teaches us patience.", self.SRC))
        self.assertTrue(writer.moralizing_phrases("It stands as a testament to courage.", self.SRC))

    def test_quick_problems_sends_to_repair(self):
        topic = {"source_text": self.SRC * 5}
        body = "Cromwell won at Dunbar. It is easy to read the day as destiny."
        probs = writer.quick_problems("Dunbar", "A battle.", body, topic)
        self.assertTrue(any("moralising" in p for p in probs))

    def test_gate_reason_present(self):
        topic = {"source_text": self.SRC, "kind": "library", "id": "t", "label": "L"}
        body = ("Cromwell won at Dunbar. " * 40) + "This is a plain lesson."
        # gate() needs a rendered page; only the moralising reason is under test here
        page = '<meta content="index,follow"/>'
        reasons, *_ = writer.gate(page, "A title long enough", "s", body, topic, "gatekeeper:mimo")
        self.assertTrue(any("moralising" in r for r in reasons))


class Facts(unittest.TestCase):
    REPLY = ("FACTS:\n- Cromwell defeated a larger Scottish army at Dunbar.\n- Prisoners were marched to Durham.\n"
             "TITLE: Dunbar\nSUMMARY: A battle in 1650.\nBODY:\nCromwell won.\n\nThe end.")

    def test_parse_draft_ignores_facts_block(self):
        t, s_, b = writer.parse_draft(self.REPLY)
        self.assertEqual(t.group(1), "Dunbar")
        self.assertTrue(b.group(1).startswith("Cromwell won."))
        self.assertNotIn("FACTS", b.group(1))

    def test_extract_facts(self):
        f = writer.extract_facts(self.REPLY)
        self.assertEqual(len(f), 2)
        self.assertTrue(f[0].startswith("Cromwell defeated"))

    def test_extract_facts_none(self):
        self.assertEqual(writer.extract_facts("TITLE: x\nSUMMARY: y\nBODY:\nz"), [])

    def test_facts_grounded(self):
        src = "Cromwell defeated a larger Scottish army at Dunbar. Prisoners were marched to Durham."
        self.assertEqual(writer.facts_grounded(writer.extract_facts(self.REPLY), src), 100)
        self.assertEqual(writer.facts_grounded(["Napoleon conquered Russia quickly"], src), 0)


class DeepAI(unittest.TestCase):
    def test_deepai_is_one_short_attempt(self):
        calls = []
        orig = writer.fetch

        def fake(url, timeout=40, data=None, headers=None, method=None):
            calls.append(timeout)
            return 200, b'{"ok": false, "answer": "(LLM query failed: )"}'
        writer.fetch = fake
        try:
            with self.assertRaises(RuntimeError):
                writer.checker_call_one("deepai", "sys", "user")
        finally:
            writer.fetch = orig
        self.assertEqual(calls, [75])

    def test_other_providers_still_retry(self):
        calls = []
        orig, orig_sleep = writer.fetch, writer.time.sleep

        def fake(url, timeout=40, data=None, headers=None, method=None):
            calls.append(timeout)
            return 200, b'{"ok": false, "answer": "x"}'
        writer.fetch = fake
        writer.time.sleep = lambda s: None
        try:
            with self.assertRaises(RuntimeError):
                writer.checker_call_one("gemini", "sys", "user")
        finally:
            writer.fetch, writer.time.sleep = orig, orig_sleep
        self.assertEqual(calls, [200, 200, 200])


if __name__ == "__main__":
    unittest.main(verbosity=2)
