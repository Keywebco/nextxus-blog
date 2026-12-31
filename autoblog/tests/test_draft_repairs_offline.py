"""Offline tests for repairing drafts that the blog writer previously discarded."""
import contextlib
import io
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import writer

SENTENCE = "The library preserves poems and describes the history of each writer clearly."
BASE = " ".join([SENTENCE] * 40)
TITLE = "The history of the library"
SUMMARY = "The library preserves poems and describes their history."


def topic():
    return {"id": "test-topic", "label": "Library history", "kind": "library",
            "url": "https://next-xus.org/library/", "source_title": "Library history",
            "source_text": BASE + " " + " ".join(["Additional recorded detail remains available."] * 5)}


class DraftRepairs(unittest.TestCase):
    def setUp(self):
        self.topic = topic()

    def prune(self, body, title=TITLE, summary=SUMMARY):
        with contextlib.redirect_stdout(io.StringIO()):
            return writer.prune_draft(self.topic, title, summary, body)

    def test_overlong_and_forbidden_mentions_request_repair(self):
        self.assertTrue(any("maximum" in p for p in writer.quick_problems(
            TITLE, SUMMARY, " ".join([SENTENCE] * 68), self.topic)))
        self.assertTrue(any("Grok" in p for p in writer.quick_problems(
            TITLE, SUMMARY, BASE + " The library mentioned Grok yesterday.", self.topic)))

    def test_clean_draft_unchanged(self):
        body = "## History\n" + BASE
        self.assertEqual(writer.quick_problems(TITLE, SUMMARY, body, self.topic), [])
        self.assertEqual(self.prune(body), body)

    def test_removes_only_unsupported_sentence(self):
        body = BASE + "\n\n## Later collection\nThe library acquired 879 boxes. The library preserves poems.\n"
        out = self.prune(body)
        self.assertNotIn("879", out)
        self.assertIn("## Later collection\nThe library preserves poems.", out)
        self.assertTrue(out.startswith(BASE))

    def test_removes_empty_heading_and_forbidden_mention(self):
        out = self.prune(BASE + "\n\n## Other systems\nThe library mentioned x.AI yesterday.")
        self.assertEqual(out, BASE)

    def test_shortens_overlong_draft_at_sentence_boundary(self):
        body = " ".join([SENTENCE] * 65) + "\n\n## Closing\n" + " ".join([SENTENCE] * 3)
        self.assertGreater(writer.word_count(body), 720)
        out = self.prune(body)
        self.assertLessEqual(writer.word_count(out), 720)
        self.assertGreaterEqual(writer.word_count(out), 380)
        self.assertTrue(out.endswith("clearly."))
        self.assertNotIn("## Closing", out)

    def test_unsafe_removals_leave_original(self):
        cases = [
            BASE + " The library acquired 879 boxes. They remained in storage.",
            " ".join([SENTENCE] * 29) + " The library acquired 879 boxes.",
            BASE + " The library acquired 879 boxes and",
            BASE + " " + " ".join(["The library acquired 879 boxes along with many other archived objects."] * 20),
            BASE + ' The librarian said, "The library acquired 879 boxes. The collection grew."',
        ]
        for body in cases:
            with self.subTest(body=body[-150:]):
                self.assertEqual(self.prune(body), body)

    def test_unsupported_title_or_summary_not_repaired_by_deleting_body(self):
        body = BASE + " The library acquired 879 boxes."
        self.assertEqual(self.prune(body, title="The history of 879 boxes"), body)
        self.assertEqual(self.prune(body, summary="The library acquired 879 boxes."), body)

    def test_abbreviations_and_decimals(self):
        self.assertEqual(writer._sentences("Dr. Smith visited the library. The reading measured 3.5 units."),
                         ["Dr. Smith visited the library.", "The reading measured 3.5 units."])

    def test_repair_prompt_uses_short_source_length(self):
        short = dict(self.topic, source_text=" ".join(["library"] * 300))
        calls = []
        def fake(system, user):
            calls.append(user)
            return f"TITLE: {TITLE}\nSUMMARY: {SUMMARY}\nBODY:\n{BASE}", "gatekeeper:mimo"
        with mock.patch.object(writer, "writer_call", fake), contextlib.redirect_stdout(io.StringIO()):
            writer.repair_post(short, TITLE, SUMMARY, BASE, ["problem"], "gatekeeper:mimo")
        lo, _, aim_lo, aim_hi, _, _ = writer.length_plan(short)
        self.assertIn(f"Keep about {aim_lo} to {aim_hi} words", calls[0])
        self.assertNotIn("450 to 650", calls[0])


class MainFlow(unittest.TestCase):
    def run_flow(self, body, verdicts=("PASS", "PASS"), root_source=None):
        original = Path(writer.__file__).resolve().parent.parent
        with tempfile.TemporaryDirectory() as td, contextlib.ExitStack() as st:
            root = Path(td)
            (root / "autoblog").mkdir()
            (root / "posts").mkdir()
            shutil.copy(original / "posts/look-up-in-december.html", root / "posts/look-up-in-december.html")
            (root / "autoblog/topics.json").write_text(json.dumps({"rotation": ["library"]}))
            (root / "autoblog/topics-log.json").write_text(json.dumps({"used": []}))
            (root / "index.html").write_text("<html></html>")
            (root / "feed.xml").write_text("<rss><channel></channel></rss>")
            checks, repairs = [], []
            def check(prov, system, user):
                checks.append((prov, user))
                v = verdicts[min(len(checks) - 1, len(verdicts) - 1)]
                if v == "PASS":
                    return "VERDICT: PASS\nUNSUPPORTED:\n- none", f"gatekeeper:{prov}"
                return "VERDICT: FAIL\nUNSUPPORTED:\n- Unsupported statement.", f"gatekeeper:{prov}"
            def repair(t, title, summary, b, problems, model):
                repairs.append(problems)
                return title, summary, b, model
            patches = {
                "ROOT": root, "AB": root / "autoblog", "POSTS": root / "posts",
                "TEMPLATE_POST": root / "posts/look-up-in-december.html",
                "note_missed_slots": lambda *a: None,
                "daily_zero_post_note": lambda *a: None,
                "pick_topic": lambda *a: topic(),
                "write_post": lambda *a: (TITLE, SUMMARY, body, "gatekeeper:mimo"),
                "repair_post": repair,
                "expand_post": lambda t, ti, su, b, m: (ti, su, b, m),
                "checker_call_one": check,
                "status_of": lambda *a: 200,
                "fetch": mock.Mock(side_effect=AssertionError("network forbidden")),
                "gh": mock.Mock(side_effect=AssertionError("GitHub forbidden")),
                "add_card": lambda index, *a: index,
                "add_feed_item": lambda feed, *a: feed,
            }
            for k, v in patches.items():
                st.enter_context(mock.patch.object(writer, k, v))
            st.enter_context(mock.patch.dict("os.environ", {"AUTOBLOG_ATTEMPTS": "1"}, clear=True))
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = writer.main()
            published = [p.read_text() for p in (root / "posts").glob("*.html")
                         if p.name != "look-up-in-december.html"]
            return rc, published, checks, repairs, out.getvalue()

    def test_previously_discarded_drafts_reach_both_checkers(self):
        drafts = [
            " ".join([SENTENCE] * 68),
            BASE + " The library mentioned Grok yesterday.",
            BASE + " The library acquired 879 boxes.",
        ]
        for body in drafts:
            with self.subTest(end=body[-60:]):
                rc, published, checks, repairs, log = self.run_flow(body)
                self.assertEqual(rc, 0, log)
                self.assertEqual(len(published), 1)
                self.assertEqual(len({c[0] for c in checks}), 2)
                self.assertEqual(len(repairs), 1)
                self.assertNotIn("879 boxes", published[0])
                self.assertNotIn("mentioned Grok", published[0])

    def test_checker_failure_still_blocks_repaired_draft(self):
        rc, published, checks, _, log = self.run_flow(
            BASE + " The library acquired 879 boxes.", verdicts=("FAIL", "FAIL"))
        self.assertEqual(rc, 1, log)
        self.assertEqual(published, [])
        self.assertGreaterEqual(len(checks), 1)

    def test_unsafe_draft_still_blocked_before_checkers(self):
        rc, published, checks, _, log = self.run_flow(
            BASE + " The library acquired 879 boxes. They remained in storage.")
        self.assertEqual(rc, 1, log)
        self.assertEqual(published, [])
        self.assertEqual(checks, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
