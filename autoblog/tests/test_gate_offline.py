"""Offline tests for the cut-off check and the checker-disagreement repair.
No network: the checkers and the writer are replaced by fakes."""
import json
import os, sys, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import writer  # noqa: E402

PASS = "VERDICT: PASS\nUNSUPPORTED:\n- none"
FAIL_ITEMS = "VERDICT: FAIL\nUNSUPPORTED:\n- The roots of the clash lay in the aftermath of the English civil war."
FAIL_NONE = "VERDICT: FAIL\nUNSUPPORTED:\n- none"



def stub_claim_check(testcase):
    """gate() calls the live checkers; offline tests must never touch the network."""
    orig = writer.claim_check
    def fake(*a, **k):
        return True, "gatekeeper:stub", "VERDICT: PASS"
    fake.last_detail = {}
    writer.claim_check = fake
    testcase.addCleanup(setattr, writer, "claim_check", orig)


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
        self._orig_checker = writer.checker_call_one
        self.addCleanup(setattr, writer, "checker_call_one", self._orig_checker)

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
        self.fake_checkers({"deepseek": FAIL_ITEMS, "gemini": RuntimeError("429")})
        ok, _, _ = writer.claim_check(self.topic, "t", "s", "b", "gatekeeper:mimo", need_two_answers=True)
        self.assertFalse(ok)
        self.assertFalse(writer.claim_check.last_detail["disagreement"])

    def test_checker_pool_is_deepseek_gemini_openrouter(self):
        self.assertEqual(writer.required_checkers("gatekeeper:mimo"), ["deepseek", "gemini", "openrouter"])
        self.assertEqual(writer.required_checkers("gatekeeper:deepseek"), ["gemini", "openrouter"])

    def test_one_pass_and_one_unavailable_fails_closed(self):
        self.fake_checkers({"deepseek": PASS, "gemini": RuntimeError("429")})
        with self.assertRaises(RuntimeError):
            writer.claim_check(self.topic, "t", "s", "b", "gatekeeper:mimo", need_two_answers=True)

    def test_two_passes(self):
        self.fake_checkers({"deepseek": PASS, "gemini": PASS})
        ok, _, _ = writer.claim_check(self.topic, "t", "s", "b", "gatekeeper:mimo", need_two_answers=True)
        self.assertTrue(ok)

    def test_writer_provider_never_checks(self):
        self.fake_checkers({"gemini": PASS, "openrouter": PASS})
        ok, models, _ = writer.claim_check(self.topic, "t", "s", "b", "gatekeeper:deepseek", need_two_answers=True)
        self.assertTrue(ok)
        self.assertNotIn("deepseek", self.calls)
        self.assertEqual(models, "gatekeeper:gemini+gatekeeper:openrouter")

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
        stub_claim_check(self)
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


class Retries(unittest.TestCase):
    def _run(self, provider, reply):
        calls = []
        orig, orig_sleep = writer.fetch, writer.time.sleep

        def fake(url, timeout=40, data=None, headers=None, method=None):
            calls.append(timeout)
            return 200, reply
        writer.fetch = fake
        writer.time.sleep = lambda s: None
        try:
            with self.assertRaises(RuntimeError):
                writer.checker_call_one(provider, "sys", "user")
        finally:
            writer.fetch, writer.time.sleep = orig, orig_sleep
        return calls

    def test_payment_required_is_not_retried(self):
        calls = self._run("deepseek", b'{"ok": false, "answer": "(LLM query failed: deepseek HTTP 402 Payment Required)"}')
        self.assertEqual(calls, [200])

    def test_old_gatekeeper_402_text_is_not_retried(self):
        calls = self._run("deepseek", b'{"ok": false, "answer": "(LLM query failed: Client error \'402 Payment Required\' for url x)"}')
        self.assertEqual(calls, [200])

    def test_auth_error_is_not_retried(self):
        self.assertEqual(self._run("gemini", b'{"ok": false, "answer": "(LLM query failed: gemini HTTP 403 Forbidden)"}'), [200])

    def test_other_providers_still_retry(self):
        calls = []
        orig, orig_sleep = writer.fetch, writer.time.sleep

        def fake(url, timeout=40, data=None, headers=None, method=None):
            calls.append(timeout)
            return 200, b'{"ok": false, "answer": "(LLM query failed: gemini HTTP 503)"}'
        writer.fetch = fake
        writer.time.sleep = lambda s: None
        try:
            with self.assertRaises(RuntimeError):
                writer.checker_call_one("gemini", "sys", "user")
        finally:
            writer.fetch, writer.time.sleep = orig, orig_sleep
        self.assertEqual(calls, [200, 200, 200])


class ShortSources(unittest.TestCase):
    def topic(self, n):
        return {"source_text": " ".join(["word"] * n), "kind": "library", "label": "L", "id": "t"}

    def test_long_source_keeps_380(self):
        self.assertEqual(writer.min_words_for(self.topic(2000)), 380)
        self.assertEqual(writer.length_plan(self.topic(2000)), (380, 550, 500, 650, 420, 700))

    def test_short_source_gets_lower_minimum(self):
        self.assertEqual(writer.min_words_for(self.topic(313)), 250)
        self.assertEqual(writer.min_words_for(self.topic(240)), 200)
        self.assertEqual(writer.min_words_for(self.topic(399)), 319)

    def test_floor_is_200(self):
        self.assertEqual(writer.min_words_for(self.topic(120)), 200)

    def test_plan_for_short_source_does_not_ask_for_padding(self):
        lo, target, aim_lo, aim_hi, floor, ceiling = writer.length_plan(self.topic(313))
        self.assertEqual(lo, 250)
        self.assertLessEqual(target, 330)
        self.assertGreaterEqual(target, lo + 30)
        self.assertLess(target, 380)

    def test_gate_accepts_short_post_for_short_source(self):
        stub_claim_check(self)
        t = self.topic(313)
        reasons, *_ = writer.gate('<meta content="index,follow"/>', "A title long enough", "s", "Word. " * 300, t, "gatekeeper:mimo")
        self.assertFalse(any(r.startswith("length") for r in reasons))
        reasons, *_ = writer.gate('<meta content="index,follow"/>', "A title long enough", "s", "Word. " * 200, t, "gatekeeper:mimo")
        self.assertTrue(any(r.startswith("length 200 words, outside 250") for r in reasons))

    def test_gate_still_requires_380_for_long_source(self):
        stub_claim_check(self)
        t = self.topic(2000)
        reasons, *_ = writer.gate('<meta content="index,follow"/>', "A title long enough", "s", "Word. " * 300, t, "gatekeeper:mimo")
        self.assertTrue(any(r.startswith("length 300 words, outside 380") for r in reasons))


class SpellingPrompt(unittest.TestCase):
    def test_checker_prompt_asks_for_typos(self):
        self.assertIn("clear typo", writer.CHECK_SYSTEM)
        self.assertIn("outliven", writer.CHECK_SYSTEM)

    def test_typo_flagged_by_checker_fails_the_post(self):
        txt = "VERDICT: FAIL\nUNSUPPORTED:\n- 'outliven' is a misspelling of 'outlived'"
        self.assertFalse(writer.parse_verdict(txt))
        self.assertEqual(len(writer.unsupported_items(txt)), 1)


class CheckerNoise(unittest.TestCase):
    SRC = "The levy was called corvee labour. NextXus keeps the record."

    def test_spelling_flag_on_source_word_is_dropped(self):
        items = ["corvee (misspelling; fix: corvée) - flag as UNSUPPORTED"]
        self.assertEqual(writer.clean_items(items, self.SRC), [])

    def test_real_typo_is_kept(self):
        items = ["'outliven' is a misspelling of 'outlived'"]
        self.assertEqual(writer.clean_items(items, self.SRC), items)

    def test_next_xus_spelling_complaint_is_dropped(self):
        items = ["Next-Xus (spelled Next-Xus in POST, but NextXus in SOURCE TEXT)"]
        self.assertEqual(writer.clean_items(items, self.SRC), [])

    def test_no_issue_item_is_dropped(self):
        items = ["The canal was dug in the west (omission alone is not a false claim; no issue)"]
        self.assertEqual(writer.clean_items(items, self.SRC), [])

    def test_real_unsupported_claim_is_kept(self):
        items = ["The canal carried 5,000 boats a year"]
        self.assertEqual(writer.clean_items(items, self.SRC), items)

    def test_fail_with_only_noise_counts_as_pass(self):
        txt = "VERDICT: FAIL\nUNSUPPORTED:\n- Next-Xus (spelled Next-Xus in POST, but NextXus in SOURCE TEXT)"
        self.assertEqual(writer.judge_verdict(txt, self.SRC), (True, []))

    def test_fail_with_real_item_stays_fail(self):
        txt = "VERDICT: FAIL\nUNSUPPORTED:\n- Next-Xus spelling\n- The canal carried 5,000 boats a year"
        ok, items = writer.judge_verdict(txt, self.SRC)
        self.assertFalse(ok)
        self.assertEqual(items, ["The canal carried 5,000 boats a year"])

    def test_fail_without_items_stays_fail(self):
        self.assertFalse(writer.judge_verdict("VERDICT: FAIL\nUNSUPPORTED:\nnone", self.SRC)[0])

    def test_clean_pass_stays_pass(self):
        self.assertEqual(writer.judge_verdict("VERDICT: PASS\nUNSUPPORTED:\n- none", self.SRC), (True, []))

    def test_missing_verdict_is_not_pass(self):
        self.assertFalse(writer.judge_verdict("looks fine", self.SRC)[0])

    def test_gatekeeper_429_is_not_retried(self):
        calls = []
        orig, orig_sleep = writer.fetch, writer.time.sleep

        def fake(url, timeout=40, data=None, headers=None, method=None):
            calls.append(1)
            raise RuntimeError("HTTP Error 429: Too Many Requests")
        writer.fetch, writer.time.sleep = fake, (lambda s: None)
        try:
            with self.assertRaises(RuntimeError):
                writer.gatekeeper_post_ask("s", "u", "deepseek")
        finally:
            writer.fetch, writer.time.sleep = orig, orig_sleep
        self.assertEqual(len(calls), 1)


class OpenRouterChecker(unittest.TestCase):
    def setUp(self):
        self.topic = {"source_text": "x " * 400, "kind": "library", "id": "t", "label": "L"}
        self.calls = []
        self._orig = writer.checker_call_one
        self.addCleanup(setattr, writer, "checker_call_one", self._orig)

    def fake(self, answers):
        def f(prov, system, user):
            self.calls.append(prov)
            a = answers[prov]
            if isinstance(a, Exception):
                raise a
            return a, f"gatekeeper:{prov}"
        writer.checker_call_one = f

    def test_deepseek_down_gemini_plus_openrouter_pass(self):
        self.fake({"deepseek": RuntimeError("deepseek HTTP 402"), "gemini": PASS, "openrouter": PASS})
        ok, models, _ = writer.claim_check(self.topic, "t", "s", "b", "gatekeeper:mimo", need_two_answers=True)
        self.assertTrue(ok)
        self.assertEqual(models, "gatekeeper:gemini+gatekeeper:openrouter")

    def test_gemini_down_deepseek_plus_openrouter_pass(self):
        self.fake({"deepseek": PASS, "gemini": RuntimeError("429"), "openrouter": PASS})
        ok, models, _ = writer.claim_check(self.topic, "t", "s", "b", "gatekeeper:mimo", need_two_answers=True)
        self.assertTrue(ok)
        self.assertEqual(models, "gatekeeper:deepseek+gatekeeper:openrouter")

    def test_two_passes_do_not_call_openrouter(self):
        self.fake({"deepseek": PASS, "gemini": PASS, "openrouter": PASS})
        writer.claim_check(self.topic, "t", "s", "b", "gatekeeper:mimo", need_two_answers=True)
        self.assertEqual(self.calls, ["deepseek", "gemini"])

    def test_openrouter_fail_blocks_the_post(self):
        self.fake({"deepseek": RuntimeError("402"), "gemini": PASS, "openrouter": FAIL_ITEMS})
        ok, _, _ = writer.claim_check(self.topic, "t", "s", "b", "gatekeeper:mimo", need_two_answers=True)
        self.assertFalse(ok)
        self.assertTrue(writer.claim_check.last_detail["disagreement"])

    def test_openrouter_alone_is_not_enough(self):
        self.fake({"deepseek": RuntimeError("402"), "gemini": RuntimeError("429"), "openrouter": PASS})
        with self.assertRaises(RuntimeError):
            writer.claim_check(self.topic, "t", "s", "b", "gatekeeper:mimo", need_two_answers=True)

    def test_openrouter_never_the_writer_and_never_grok(self):
        self.assertNotIn("openrouter", writer.required_checkers("gatekeeper:openrouter"))
        for w in ("gatekeeper:mimo", "gatekeeper:deepseek", "gatekeeper:gemini"):
            self.assertFalse({"grok", "xai"} & set(writer.required_checkers(w)))

    def test_openrouter_call_uses_one_pinned_post_with_long_timeout(self):
        calls = []
        orig, orig_sleep = writer.fetch, writer.time.sleep

        def fake(url, timeout=40, data=None, headers=None, method=None):
            calls.append((timeout, json.loads(data)["provider"]))
            return 200, b'{"ok": true, "answer": "VERDICT: PASS\\nUNSUPPORTED:\\n- none", "provider": "openrouter", "sources": []}'
        writer.fetch, writer.time.sleep = fake, (lambda s: None)
        try:
            text, model = writer.checker_call_one("openrouter", "sys", "user")
        finally:
            writer.fetch, writer.time.sleep = orig, orig_sleep
        self.assertEqual(calls, [(250, "openrouter")])
        self.assertEqual(model, "gatekeeper:openrouter")


class Pinning(unittest.TestCase):
    """The writer is pinned to MiMo and every checker is pinned to one named provider."""

    def run_with_fake_fetch(self, fn):
        sent = []
        orig, orig_sleep = writer.fetch, writer.time.sleep

        def fake(url, timeout=40, data=None, headers=None, method=None):
            sent.append((method, url, json.loads(data) if data else None))
            prov = json.loads(data)["provider"] if data else "mimo"
            return 200, json.dumps({"ok": True, "answer": "text", "provider": prov, "sources": []}).encode()
        writer.fetch, writer.time.sleep = fake, (lambda s: None)
        saved = {k: os.environ.pop(k) for k in ("MIMO_API_KEY", "DEEPSEEK_API_KEY") if k in os.environ}
        try:
            fn()
        finally:
            writer.fetch, writer.time.sleep = orig, orig_sleep
            os.environ.update(saved)
        return sent

    def test_writer_posts_pinned_to_mimo(self):
        sent = self.run_with_fake_fetch(lambda: writer.writer_call("sys", "user"))
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0][0], "POST")
        self.assertEqual(sent[0][2]["provider"], "mimo")
        self.assertTrue(sent[0][2]["raw"])

    def test_every_checker_is_pinned_and_none_is_mimo_or_grok(self):
        for prov in writer.required_checkers("gatekeeper:mimo"):
            sent = self.run_with_fake_fetch(lambda: writer.checker_call_one(prov, "s", "u"))
            self.assertEqual([x[2]["provider"] for x in sent], [prov])
            self.assertNotIn(prov, ("mimo", "grok", "xai"))

    def test_get_fallback_asks_for_the_hard_chain(self):
        orig = writer.fetch
        seen = []

        def fake(url, timeout=40, data=None, headers=None, method=None):
            seen.append(url)
            if "/status" in url:
                return 200, b'{"llm": {"last_provider": "mimo"}}'
            return 200, b'{"answer": "x", "sources": []}'
        writer.fetch = fake
        try:
            writer.gatekeeper_call("hello world")
        finally:
            writer.fetch = orig
        self.assertTrue(seen[0].startswith(writer.GATEKEEPER.rstrip("/") + "/ask?difficulty=hard&q="))


LIB_1237_SOURCE = (
    "In two oh nine BCE, Modu, son of the Xiongnu ruler Touman, seized power by killing his father. "
    "In two hundred BCE he trapped the Han founder Liu Bang at Baideng."
)


class SpelledNumbers(unittest.TestCase):
    """Spelled-out numbers and years in the source match their digit forms in the draft."""

    def test_lib_1237_dates_are_supported(self):
        draft = "In 209 BCE, Modu seized power. In 200 BCE he trapped Liu Bang at Baideng."
        self.assertEqual(writer.numbers_unsupported(draft, LIB_1237_SOURCE, "2026-12-10"), [])

    def test_wrong_date_is_still_flagged(self):
        self.assertEqual(writer.numbers_unsupported("In 208 BCE.", LIB_1237_SOURCE, "2026-12-10"), ["208"])

    def test_spelled_readings(self):
        cases = {
            "two hundred BCE": {"200"},
            "two oh nine BCE": {"209"},
            "two hundred and nine": {"209"},
            "nineteen forty-five": {"1945"},
            "twenty two books": {"22"},
            "four hundred thirteen CE": {"413"},
        }
        for text, want in cases.items():
            self.assertEqual(writer.spelled_numbers(text), want, text)

    def test_spelled_draft_number_matches_digit_source(self):
        self.assertEqual(writer.numbers_unsupported("It lasted two hundred years.", "It lasted 200 years.", "2026-12-10"), [])

    def test_one_in_prose_is_not_a_number(self):
        self.assertEqual(writer.numbers_unsupported("No one doubted it.", "The people agreed.", "2026-12-10"), [])


class FooterHyphen(unittest.TestCase):
    def test_new_posts_link_back_to_the_next_xus_blog(self):
        topic = {"id": "lib-1", "kind": "library", "url": "https://next-xus.org/library/#1",
                 "label": "x", "source_title": "x"}
        page = writer.render(topic, "T", "S", "Body text.", "t", "2026-12-10", "gatekeeper:mimo")
        self.assertIn("Back to the Next-Xus Blog", page)
        self.assertNotIn("Back to the NextXus Blog", page)


if __name__ == "__main__":
    unittest.main(verbosity=2)
