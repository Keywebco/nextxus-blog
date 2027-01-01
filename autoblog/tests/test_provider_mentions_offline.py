"""Offline tests for forbidden-provider mentions across the whole blog post."""
import contextlib
import io
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import writer

SENTENCE = "The library preserves poems and describes the history of each writer clearly."
BASE = " ".join([SENTENCE] * 40)
TITLE = "The history of the library"
SUMMARY = "The library preserves poems and describes their history."
SPELLINGS = ["Grok", "grok", "GROK", "gRoK", "xAI", "xai", "XAI", "XAi", "X.AI", "x.ai", "x.Ai"]
NORMAL = [
    "The library preserves poems.",
    "Grokker and grokking and ungrok are different words.",
    "Xxai, xairline and maxai are different words.",
    "The next.air and x.aiplane entries differ.",
    "The x chain connects with air and artificial intelligence.",
    "The letter x appears near the word AI.",
]


def topic():
    return {"id": "test-topic", "label": "Library history", "kind": "library",
            "url": "https://next-xus.org/library/", "source_title": "Library history",
            "source_text": BASE}


class ProviderMentions(unittest.TestCase):
    def setUp(self):
        self.topic = topic()
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        def claim(*a, **k):
            return True, "gatekeeper:stub", "VERDICT: PASS"
        self.claim = self.stack.enter_context(mock.patch.object(writer, "claim_check", mock.Mock(side_effect=claim)))
        self.claim.last_detail = {}
        self.stack.enter_context(mock.patch.object(writer, "status_of", lambda *a: 200))
        self.stack.enter_context(mock.patch.object(
            writer, "fetch", mock.Mock(side_effect=AssertionError("network forbidden"))))
        import canon_gate
        self.stack.enter_context(mock.patch.object(canon_gate, "check_text", lambda *a, **k: []))

    def page(self, title=TITLE, summary=SUMMARY, body=BASE, t=None):
        return writer.render(t or self.topic, title, summary, body, "test-post", "2027-01-01", "gatekeeper:mimo")

    def gate(self, page=None, title=TITLE, summary=SUMMARY, body=BASE, t=None):
        t = t or self.topic
        if page is None:
            page = self.page(title, summary, body, t)
        with contextlib.redirect_stdout(io.StringIO()):
            return writer.gate(page, title, summary, body, t, "gatekeeper:mimo")[0]

    def prune(self, body, title=TITLE, summary=SUMMARY, t=None):
        with contextlib.redirect_stdout(io.StringIO()):
            return writer.prune_draft(t or self.topic, title, summary, body)

    def test_all_spellings_in_every_draft_field_rejected_before_checkers(self):
        for name in SPELLINGS:
            for field in ("title", "summary", "body"):
                with self.subTest(name=name, field=field):
                    d = {"title": TITLE, "summary": SUMMARY, "body": BASE}
                    if field == "title":
                        d[field] = f"The history of ({name})"
                    else:
                        d[field] += f" The library mentioned {name} yesterday."
                    problems = writer.quick_problems(d["title"], d["summary"], d["body"], self.topic)
                    self.assertTrue(any("Grok or xAI" in p for p in problems), problems)
                    self.assertIn("mentions Grok/xAI", self.gate(**d))
                    self.claim.assert_not_called()

    def test_rendered_metadata_and_front_matter_rejected(self):
        extras = {
            "title": '<title>Notes on {0}</title>',
            "description": '<meta name="description" content="Notes on {0}"/>',
            "summary": '<meta property="og:description" content="Notes on {0}">',
            "tags": '<meta name="keywords" content="library, {0}"/>',
            "yaml": '---\ntitle: Library\ntags:\n  - {0}\n---\n',
            "comment": '<!-- autoblog: front matter {0} -->',
        }
        for name in SPELLINGS:
            for field, extra in extras.items():
                with self.subTest(name=name, field=field):
                    page = extra.replace("{0}", name) + self.page()
                    self.assertIn("mentions Grok/xAI", self.gate(page=page))
        self.claim.assert_not_called()

    def test_separate_draft_fields_checked_without_rendered_copy(self):
        for field in ("title", "summary", "body"):
            with self.subTest(field=field):
                d = {"title": TITLE, "summary": SUMMARY, "body": BASE}
                d[field] += " xAI."
                self.assertIn("mentions Grok/xAI", self.gate(page=self.page(), **d))

    def test_topic_metadata_rejected(self):
        fields = {
            "id": "xai",
            "source_title": "Library notes by xAI",
            "description": "Notes on X.AI",
            "summary": "Notes on x.ai",
            "tags": ["library", "GROK"],
            "keywords": "library,xai",
            "categories": ["xAI"],
            "front_matter": {"tags": ["library", "xAI"]},
            "frontmatter": "---\ntitle: xAI\n---",
            "metadata": {"xai": "library"},
        }
        for field, value in fields.items():
            with self.subTest(field=field):
                t = dict(self.topic, **{field: value})
                self.assertIn("mentions Grok/xAI", self.gate(page=self.page(), t=t))
        self.claim.assert_not_called()

    def test_html_encoded_metadata_rejected(self):
        page = '<meta name="description" content="&#120;AI"/>' + self.page()
        self.assertIn("mentions Grok/xAI", self.gate(page=page))

    def test_normal_words_do_not_trigger(self):
        for text in NORMAL:
            with self.subTest(text=text):
                self.assertIsNone(writer.BANNED_MENTION.search(text))
                body = BASE + " " + text
                t = dict(self.topic, tags=[text], description=text, front_matter={"summary": text})
                self.assertFalse(any("Grok or xAI" in p for p in
                                     writer.quick_problems(TITLE, text, body, t)))
                self.assertEqual(self.prune(body, summary=text, t=t), body)
                self.assertEqual(self.gate(summary=text, body=body, t=t), [])

    def test_clean_post_with_unpublished_source_mention_passes(self):
        t = dict(self.topic, source_text=BASE + " The wider history also mentions xAI.")
        self.assertEqual(self.gate(t=t), [])
        self.claim.assert_called_once()

    def test_body_mentions_pruned_and_mention_in_metadata_left_for_rejection(self):
        for name in SPELLINGS:
            with self.subTest(name=name):
                body = BASE + "\n\n## Notes\nThe library mentioned " + name + "."
                self.assertEqual(self.prune(body), BASE)
                self.assertEqual(self.prune(body, title=f"The history of {name}"), body)
                self.assertEqual(self.prune(body, summary=f"Notes on {name}."), body)
                self.assertEqual(self.prune(body, t=dict(self.topic, tags=[name])), body)

    def test_possessives_and_punctuation(self):
        for text in ["xAI's history", "Grok's history", "(x.ai)", "grok-based library", "History: X.AI."]:
            with self.subTest(text=text):
                self.assertTrue(writer.has_banned_mention(text))

    def test_other_forbidden_domains_still_rejected(self):
        legacy = "next-xus" + ".com"
        page = self.page() + "<!-- " + legacy + " -->"
        self.assertTrue(any("forbidden domain text" in r for r in self.gate(page=page)))

    def test_payment_required_checker_skipped_with_two_other_passes(self):
        calls = []
        def check(provider, system, user):
            calls.append(provider)
            if provider == "deepseek":
                raise RuntimeError("deepseek HTTP 402 Payment Required")
            return "VERDICT: PASS\nUNSUPPORTED:\n- none", f"gatekeeper:{provider}"
        real = REAL_CLAIM_CHECK
        with mock.patch.object(writer, "checker_call_one", check), contextlib.redirect_stdout(io.StringIO()):
            ok, models, _ = real(self.topic, TITLE, SUMMARY, BASE, "gatekeeper:mimo", need_two_answers=True)
        self.assertTrue(ok)
        self.assertEqual(calls, ["deepseek", "gemini", "openrouter"])
        self.assertEqual(models, "gatekeeper:gemini+gatekeeper:openrouter")


REAL_CLAIM_CHECK = writer.claim_check

if __name__ == "__main__":
    unittest.main(verbosity=2)
